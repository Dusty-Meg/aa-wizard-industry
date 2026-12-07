"""Tests for blueprint sync selection, parsing and saving."""

# Standard Library
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

# Django
from django.test import TestCase
from django.utils import timezone

# Alliance Auth
from allianceauth.eveonline.models import EveCharacter
from allianceauth.tests.auth_utils import AuthUtils

# Alliance Auth (External Libs)
from esi.exceptions import HTTPNotModified
from esi.models import Token
from eve_sde.models import ItemGroup, ItemType

from wizardindustry import tasks
from wizardindustry.models import CharacterBlueprint, CharacterBlueprintSync


def _create_item_types():
    group, _ = ItemGroup.objects.update_or_create(id=105, defaults={"name": "Frigate Blueprint", "published": True})
    for type_id, name in ((681, "Rifter Blueprint"), (682, "Slasher Blueprint")):
        ItemType.objects.update_or_create(
            id=type_id,
            defaults={"name": name, "group_id": group.id, "portion_size": 1, "base_price": 1},
        )


def _create_eve_character(character_id, corporation_id):
    return EveCharacter.objects.create(
        character_id=character_id,
        character_name=f"Char {character_id}",
        corporation_id=corporation_id,
        corporation_name=f"Corp {corporation_id}",
        corporation_ticker="C",
        alliance_id=None,
        alliance_name="",
        alliance_ticker="",
    )


class TestPickDue(TestCase):
    def test_never_attempted_first_and_recent_failures_wait_a_cycle(self):
        now = timezone.now()
        candidates = [("recent", "t_recent"), ("old", "t_old"), ("new", "t_new"), ("older", "t_older")]
        last_attempts = {
            "recent": now - timedelta(hours=2),  # e.g. failed 2h ago: not due again yet
            "old": now - timedelta(hours=30),
            "older": now - timedelta(hours=50),
        }

        picked = tasks._pick_due(candidates, last_attempts, now, cycle_hours=24, max_per_run=10)

        self.assertEqual(picked, ["t_new", "t_older", "t_old"])

    def test_limits_to_max_per_run(self):
        now = timezone.now()
        candidates = [(i, f"t{i}") for i in range(5)]

        picked = tasks._pick_due(candidates, {}, now, cycle_hours=24, max_per_run=2)

        self.assertEqual(len(picked), 2)


class TestParseBlueprints(TestCase):
    @classmethod
    def setUpTestData(cls):
        _create_item_types()

    def test_skips_unusable_rows_and_keeps_last_duplicate(self):
        blueprints = [
            {"item_id": 1, "type_id": 681, "quantity": -1, "runs": -1},
            {"item_id": 2, "type_id": 999999, "quantity": 1, "runs": 10},  # not in SDE
            {"item_id": None, "type_id": 681},
            {"item_id": 3, "type_id": 682, "quantity": -2, "runs": 5},
            {"item_id": 3, "type_id": 682, "quantity": -2, "runs": 7},
        ]

        parsed = tasks._parse_blueprints(blueprints)

        self.assertEqual(set(parsed), {1, 3})
        self.assertTrue(parsed[1]["is_original"])
        self.assertFalse(parsed[3]["is_original"])
        self.assertEqual(parsed[3]["runs"], 7)
        self.assertEqual(parsed[3]["eve_type"].id, 682)


class TestSaveBlueprints(TestCase):
    @classmethod
    def setUpTestData(cls):
        _create_item_types()
        cls.user = AuthUtils.create_user("bp_owner")

    def _row(self, item_id, type_id, runs):
        return CharacterBlueprint.objects.create(
            user=self.user,
            character_id=1001,
            character_name="Char 1001",
            item_id=item_id,
            eve_type_id=type_id,
            quantity=-2,
            runs=runs,
            is_original=False,
            last_synced_at=timezone.now() - timedelta(days=3),
        )

    def test_creates_updates_and_deletes_to_match_esi(self):
        self._row(1, 681, 10)  # unchanged
        self._row(2, 681, 10)  # runs change
        self._row(3, 682, 10)  # gone from ESI
        parsed = tasks._parse_blueprints(
            [
                {"item_id": 1, "type_id": 681, "quantity": -2, "runs": 10},
                {"item_id": 2, "type_id": 681, "quantity": -2, "runs": 4},
                {"item_id": 4, "type_id": 682, "quantity": -1, "runs": -1},
            ]
        )
        now = timezone.now()

        tasks._save_blueprints(
            CharacterBlueprint,
            CharacterBlueprint.objects.filter(character_id=1001),
            parsed,
            identity={"character_id": 1001},
            extra={"user": self.user, "character_name": "Char 1001"},
            now=now,
        )

        rows = {row.item_id: row for row in CharacterBlueprint.objects.filter(character_id=1001)}
        self.assertEqual(set(rows), {1, 2, 4})
        self.assertEqual(rows[2].runs, 4)
        self.assertTrue(rows[4].is_original)
        self.assertTrue(all(row.last_synced_at == now for row in rows.values()))


    def test_not_modified_keeps_rows_and_counts_as_success(self):
        self._row(1, 681, 10)
        _create_eve_character(1001, 2001)  # so AA's token signal doesn't call ESI
        token = Token.objects.create(
            user=self.user,
            character_id=1001,
            character_name="Char 1001",
            character_owner_hash="hash1001",
            access_token="a",
            refresh_token="r",
        )
        CharacterBlueprintSync.objects.create(user=self.user, character_id=1001, last_error="old error")

        with patch.object(
            tasks, "get_character_blueprints", side_effect=HTTPNotModified(status_code=304, headers={})
        ):
            synced = tasks.sync_character_blueprints(token.id)

        self.assertEqual(synced, 1)
        self.assertEqual(CharacterBlueprint.objects.filter(character_id=1001).count(), 1)
        sync_state = CharacterBlueprintSync.objects.get(user=self.user, character_id=1001)
        self.assertIsNone(sync_state.last_error)
        self.assertIsNotNone(sync_state.last_success_at)
        row = CharacterBlueprint.objects.get(character_id=1001)
        self.assertEqual(row.last_synced_at, sync_state.last_success_at)

class TestSyncAllCorporationBlueprints(TestCase):
    def test_maps_corporations_from_eve_character_without_esi(self):
        _create_eve_character(1001, 2001)
        _create_eve_character(1002, 2001)  # same user and corp as 1001: one sync
        _create_eve_character(1003, 2002)
        tokens = [
            SimpleNamespace(id=11, user_id=1, character_id=1001),
            SimpleNamespace(id=12, user_id=1, character_id=1002),
            SimpleNamespace(id=13, user_id=2, character_id=1003),
            SimpleNamespace(id=14, user_id=3, character_id=1999),  # unknown to AA: skipped
        ]

        with patch.object(tasks, "_corporation_scoped_tokens_queryset", return_value=tokens), patch.object(
            tasks, "sync_corporation_blueprints"
        ) as mock_sync:
            synced = tasks.sync_all_corporation_blueprints()

        self.assertEqual(synced, 2)
        self.assertEqual(sorted(c.args[0] for c in mock_sync.call_args_list), [11, 13])
