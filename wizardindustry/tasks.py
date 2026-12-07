"""App Tasks"""

# Standard Library
import logging
from datetime import timedelta

# Third Party
from celery import shared_task
from django.db import transaction
from django.utils import timezone
from esi.exceptions import HTTPNotModified
from esi.models import Token

from allianceauth.eveonline.models import EveCharacter
from eve_sde.models import ItemType

from . import app_settings
from .helpers.esi import get_character_blueprints, get_corporation_blueprints
from .models import (
    CharacterBlueprint,
    CharacterBlueprintSync,
    CorporationBlueprint,
    CorporationBlueprintSync,
)

logger = logging.getLogger(__name__)

# Blueprint fields taken from ESI, compared to decide whether a row needs an update.
BLUEPRINT_FIELDS = (
    "eve_type",
    "quantity",
    "runs",
    "material_efficiency",
    "time_efficiency",
    "location_id",
    "location_flag",
    "is_original",
)


def _is_original_blueprint(quantity, runs):
    if runs in (None, -1):
        return True

    return quantity == -1


def _field_value(item, field_name, default=None):
    if isinstance(item, dict):
        return item.get(field_name, default)

    return getattr(item, field_name, default)


def _tokens_with_scope(scope):
    # No require_valid(): it refreshes every expired token in the queryset over SSO,
    # one call at a time, and deletes those that fail. Applied before the scope filter
    # that meant every token in AA, every hourly run. django-esi refreshes a token when
    # it is used for an ESI call, and AA's esi.tasks.cleanup_token_subset deletes dead
    # tokens, so selecting by scope is enough here.
    queryset = Token.objects.select_related("user")

    if hasattr(queryset, "require_scopes"):
        queryset = queryset.require_scopes([scope])
    else:
        queryset = queryset.filter(scopes__name=scope)

    return queryset.distinct()


def _scoped_tokens_queryset():
    return _tokens_with_scope(app_settings.WIZARDINDUSTRY_BLUEPRINT_SCOPE)


def _corporation_scoped_tokens_queryset():
    return _tokens_with_scope(app_settings.WIZARDINDUSTRY_CORPORATION_BLUEPRINT_SCOPE)


def _pick_due(candidates, last_attempts, now, cycle_hours, max_per_run):
    """Return up to max_per_run candidates that are due a sync, most overdue first.

    ``candidates`` is a list of (key, token) and ``last_attempts`` maps key to the
    sync row's updated_at, which is saved on every attempt, successful or not. Using
    the last attempt rather than the last success means a token that keeps failing is
    retried once per cycle instead of taking a slot at the front of every run.
    Never-attempted keys go first.
    """
    stale_after = now - timedelta(hours=cycle_hours)
    due = []
    for key, token in candidates:
        last_attempt = last_attempts.get(key)
        if last_attempt is None:
            due.append((float("inf"), token))
        elif last_attempt <= stale_after:
            due.append(((now - last_attempt).total_seconds(), token))

    due.sort(key=lambda row: row[0], reverse=True)
    return [token for _, token in due[:max_per_run]]


def _parse_blueprints(blueprints):
    """Return {item_id: field values} for usable ESI blueprints.

    Item types are looked up in one query. Blueprints with no item or type id, or a
    type missing from the SDE, are skipped. A repeated item_id keeps the last entry.
    """
    raw = {}
    for blueprint in blueprints:
        item_id = _field_value(blueprint, "item_id")
        type_id = _field_value(blueprint, "type_id")
        if item_id is None or type_id is None:
            continue
        raw[item_id] = (type_id, blueprint)

    item_types = ItemType.objects.in_bulk({type_id for type_id, _ in raw.values()})

    parsed = {}
    for item_id, (type_id, blueprint) in raw.items():
        eve_type = item_types.get(type_id)
        if eve_type is None:
            continue
        quantity = _field_value(blueprint, "quantity")
        runs = _field_value(blueprint, "runs")
        parsed[item_id] = {
            "eve_type": eve_type,
            "quantity": quantity,
            "runs": runs,
            "material_efficiency": _field_value(blueprint, "material_efficiency"),
            "time_efficiency": _field_value(blueprint, "time_efficiency"),
            "location_id": _field_value(blueprint, "location_id"),
            "location_flag": _field_value(blueprint, "location_flag"),
            "is_original": _is_original_blueprint(quantity, runs),
        }
    return parsed


def _save_blueprints(model, existing_qs, parsed, identity, extra, now):
    """Make the rows in existing_qs match parsed, in a handful of queries.

    New blueprints are bulk created, rows whose values changed are bulk updated,
    blueprints no longer returned by ESI are deleted, and every remaining row gets
    last_synced_at = now in a single UPDATE.
    """
    existing = {row.item_id: row for row in existing_qs}
    update_fields = list(BLUEPRINT_FIELDS) + list(extra)

    to_create = []
    to_update = []
    for item_id, fields in parsed.items():
        values = {**fields, **extra}
        row = existing.get(item_id)
        if row is None:
            to_create.append(model(item_id=item_id, last_synced_at=now, **identity, **values))
            continue
        changed = False
        for name, value in values.items():
            field = model._meta.get_field(name)
            current = getattr(row, field.attname)
            new = value.pk if field.is_relation and value is not None else value
            if current != new:
                setattr(row, name, value)
                changed = True
        if changed:
            to_update.append(row)

    stale_pks = [row.pk for item_id, row in existing.items() if item_id not in parsed]

    with transaction.atomic():
        if stale_pks:
            model.objects.filter(pk__in=stale_pks).delete()
        model.objects.bulk_create(to_create, batch_size=500)
        model.objects.bulk_update(to_update, update_fields, batch_size=500)
        existing_qs.update(last_synced_at=now)


@shared_task
def sync_character_blueprints(token_id):
    try:
        token = Token.objects.select_related("user").get(id=token_id)
    except Token.DoesNotExist:
        return 0

    if token.user is None:
        return 0

    sync_state, _ = CharacterBlueprintSync.objects.get_or_create(
        user=token.user,
        character_id=token.character_id,
        defaults={"character_name": token.character_name},
    )

    now = timezone.now()

    existing_qs = CharacterBlueprint.objects.filter(character_id=token.character_id)

    try:
        try:
            parsed = _parse_blueprints(get_character_blueprints(token))
        except HTTPNotModified:
            # ETag matched: blueprints unchanged since the last fetch, keep the stored rows.
            synced = _mark_unchanged(existing_qs, now)
        else:
            _save_blueprints(
                CharacterBlueprint,
                existing_qs,
                parsed,
                identity={"character_id": token.character_id},
                extra={"user": token.user, "character_name": token.character_name},
                now=now,
            )
            synced = len(parsed)

        sync_state.character_name = token.character_name
        sync_state.last_success_at = now
        sync_state.last_error = None
        sync_state.save(update_fields=["character_name", "last_success_at", "last_error", "updated_at"])

        return synced
    except Exception as ex:
        logger.exception("Failed syncing blueprints for character %s", token.character_id)
        sync_state.character_name = token.character_name
        sync_state.last_error = str(ex)[:1000]
        sync_state.save(update_fields=["character_name", "last_error", "updated_at"])

    return 0


@shared_task
def sync_all_character_blueprints():
    if not app_settings.WIZARDINDUSTRY_BLUEPRINT_SYNC_ENABLED:
        return 0

    now = timezone.now()
    max_per_run = max(1, int(app_settings.WIZARDINDUSTRY_BLUEPRINT_SYNC_MAX_PER_RUN))

    deduped_tokens = {}
    for token in _scoped_tokens_queryset():
        if token.character_id not in deduped_tokens:
            deduped_tokens[token.character_id] = token

    if not deduped_tokens:
        return 0

    tokens = list(deduped_tokens.values())
    last_attempts = {
        (row["user_id"], row["character_id"]): row["updated_at"]
        for row in CharacterBlueprintSync.objects.filter(
            user_id__in=[token.user_id for token in tokens],
            character_id__in=[token.character_id for token in tokens],
        ).values("user_id", "character_id", "updated_at")
    }

    selected_tokens = _pick_due(
        [((token.user_id, token.character_id), token) for token in tokens],
        last_attempts,
        now,
        int(app_settings.WIZARDINDUSTRY_BLUEPRINT_SYNC_CYCLE_HOURS),
        max_per_run,
    )

    for token in selected_tokens:
        sync_character_blueprints(token.id)

    return len(selected_tokens)


def _mark_unchanged(existing_qs, now):
    """ESI returned 304 Not Modified: the stored rows are current, so just mark them synced."""
    return existing_qs.update(last_synced_at=now)


def _corporations_for_characters(character_ids):
    """Map character_id -> (corporation_id, corporation_name) from AA's EveCharacter.

    AA keeps these up to date, so no ESI calls are needed. A character AA doesn't
    know is left out and skipped until AA has it.
    """
    return {
        row["character_id"]: (row["corporation_id"], row["corporation_name"])
        for row in EveCharacter.objects.filter(character_id__in=character_ids).values(
            "character_id", "corporation_id", "corporation_name"
        )
    }


@shared_task
def sync_corporation_blueprints(token_id):
    try:
        token = Token.objects.select_related("user").get(id=token_id)
    except Token.DoesNotExist:
        return 0

    if token.user is None:
        return 0

    corporation = _corporations_for_characters([token.character_id]).get(token.character_id)
    if corporation is None or corporation[0] is None:
        logger.warning("Character %s is not known to AA, skipping corporation blueprints", token.character_id)
        return 0
    corporation_id, corporation_name = corporation

    sync_state, _ = CorporationBlueprintSync.objects.get_or_create(
        user=token.user,
        corporation_id=corporation_id,
        defaults={
            "corporation_name": corporation_name,
            "character_id": token.character_id,
            "character_name": token.character_name,
        },
    )

    now = timezone.now()

    existing_qs = CorporationBlueprint.objects.filter(user=token.user, corporation_id=corporation_id)

    try:
        try:
            parsed = _parse_blueprints(get_corporation_blueprints(token, corporation_id))
        except HTTPNotModified:
            # ETag matched: blueprints unchanged since the last fetch, keep the stored rows.
            synced = _mark_unchanged(existing_qs, now)
        else:
            _save_blueprints(
                CorporationBlueprint,
                existing_qs,
                parsed,
                identity={"user": token.user, "corporation_id": corporation_id},
                extra={"corporation_name": corporation_name},
                now=now,
            )
            synced = len(parsed)

        sync_state.corporation_name = corporation_name
        sync_state.character_id = token.character_id
        sync_state.character_name = token.character_name
        sync_state.last_success_at = now
        sync_state.last_error = None
        sync_state.save(
            update_fields=[
                "corporation_name",
                "character_id",
                "character_name",
                "last_success_at",
                "last_error",
                "updated_at",
            ]
        )

        return synced
    except Exception as ex:
        logger.exception("Failed syncing corporation blueprints for corporation %s", corporation_id)
        sync_state.corporation_name = corporation_name
        sync_state.character_id = token.character_id
        sync_state.character_name = token.character_name
        sync_state.last_error = str(ex)[:1000]
        sync_state.save(update_fields=["corporation_name", "character_id", "character_name", "last_error", "updated_at"])

    return 0


@shared_task
def sync_all_corporation_blueprints():
    if not app_settings.WIZARDINDUSTRY_CORPORATION_BLUEPRINT_SYNC_ENABLED:
        return 0

    now = timezone.now()
    max_per_run = max(1, int(app_settings.WIZARDINDUSTRY_CORPORATION_BLUEPRINT_SYNC_MAX_PER_RUN))

    tokens = list(_corporation_scoped_tokens_queryset())
    corporations = _corporations_for_characters({token.character_id for token in tokens})

    corporation_tokens = {}
    for token in tokens:
        corporation_id = corporations.get(token.character_id, (None, None))[0]
        if corporation_id is None:
            continue
        key = (token.user_id, corporation_id)
        if key not in corporation_tokens:
            corporation_tokens[key] = token

    if not corporation_tokens:
        return 0

    last_attempts = {
        (row["user_id"], row["corporation_id"]): row["updated_at"]
        for row in CorporationBlueprintSync.objects.filter(
            user_id__in=[key[0] for key in corporation_tokens],
            corporation_id__in=[key[1] for key in corporation_tokens],
        ).values("user_id", "corporation_id", "updated_at")
    }

    selected_tokens = _pick_due(
        list(corporation_tokens.items()),
        last_attempts,
        now,
        int(app_settings.WIZARDINDUSTRY_CORPORATION_BLUEPRINT_SYNC_CYCLE_HOURS),
        max_per_run,
    )

    for token in selected_tokens:
        sync_corporation_blueprints(token.id)

    return len(selected_tokens)
