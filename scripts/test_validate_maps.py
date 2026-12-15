#!/usr/bin/env python3
import contextlib
import copy
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPT_DIR))
import validate_maps
import compile as compile_script
import extract_map_payloads
import import_battlemaster_static_maps as battlemaster_import


ROOT = SCRIPT_DIR.parent
SAVE_PATH = ROOT / "TTSJSON" / "ftc_base.json"
MANIFEST_PATH = ROOT / "data" / "map_manifest.csv"


def find_guid(objects, guid):
    for obj in objects:
        if obj.get("GUID") == guid:
            return obj
        found = find_guid(obj.get("ContainedObjects", []), guid)
        if found:
            return found
    return None


def inline_card_terrain(card):
    """Fold a card's extracted terrain payload back into its LuaScript so a test
    can mutate terrain inline. Mirrors how MapCard reconstructs head + payload
    for cards whose terrain lives in data/maps/<guid>.lua."""
    lua = card.get("LuaScript", "") or ""
    if "objectJSONs = {" not in lua:
        payload = validate_maps.read_map_payload(card.get("GUID"))
        if payload is not None:
            card["LuaScript"] = lua + payload
    return card


class ValidateMapsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.object_states = json.loads(SAVE_PATH.read_text())["ObjectStates"]

    def test_strict_manifest_and_publishing_tags_pass(self):
        issues, ctx = validate_maps.validate(self.object_states, require_map_tags=True)
        manifest_rows, manifest_issues = validate_maps.load_map_manifest(MANIFEST_PATH)
        self.assertEqual([], manifest_issues)
        self.assertEqual(len(manifest_rows), len(ctx.cards))
        self.assertEqual([], [i for i in issues if i.level == validate_maps.ERROR])

    def test_creator_variant_decks_cover_all_layouts(self):
        manifest_rows, _ = validate_maps.load_map_manifest(MANIFEST_PATH)

        expected = {}
        for row in manifest_rows:
            match = re.search(r"\s([123])\s*-\s*", row["card_name"])
            self.assertIsNotNone(match, row["card_name"])
            key = (row["deck_guid"], int(match.group(1)), row["map_creator_tag"])
            expected[key] = expected.get(key, 0) + 1

        actual = {}
        for deck_guid in {row["deck_guid"] for row in manifest_rows}:
            deck = find_guid(self.object_states, deck_guid)
            self.assertIsNotNone(deck, deck_guid)
            for card in deck["ContainedObjects"]:
                match = re.search(r"\s([123])\s*-\s*", card["Nickname"])
                self.assertIsNotNone(match, card["Nickname"])
                creators = [tag for tag in card.get("Tags", []) if tag.startswith("map_crt_")]
                self.assertEqual(1, len(creators), card["Nickname"])
                key = (deck_guid, int(match.group(1)), creators[0])
                actual[key] = actual.get(key, 0) + 1

        self.assertEqual(expected, actual)

    def test_duplicate_layout_art_name_is_an_error(self):
        states = copy.deepcopy(self.object_states)
        deck = find_guid(states, validate_maps.LAYOUT_ART_DECK_GUID)
        duplicate = copy.deepcopy(find_guid(states, "061a28"))
        duplicate["GUID"] = "ffffff"
        deck["ContainedObjects"].append(duplicate)

        issues, _ = validate_maps.validate(states)
        matching = [i for i in issues if "multiple helper cards match" in i.message]
        self.assertEqual(1, len(matching))
        self.assertEqual(validate_maps.ERROR, matching[0].level)

    def test_back_to_selection_snapshots_loose_maps_worldwide(self):
        lua = (ROOT / "TTSLUA" / "startMenu.ttslua").read_text()
        start = lua.index("function captureRestorePoint()")
        end = lua.index("function backToSelection()", start)
        capture = lua[start:end]
        self.assertIn("for _, obj in ipairs(getAllObjects()) do", capture)
        self.assertIn('obj.hasTag("map")', capture)
        self.assertNotIn('slot.role == "deployment"', capture)

    def test_runtime_creator_suffix_parser_preserves_separator(self):
        lua = (ROOT / "TTSLUA" / "startMenu.ttslua").read_text()
        self.assertIn('local normalizedSuffix = suffix:lower()', lua)
        self.assertIn('normalized:sub(-#normalizedSuffix) == normalizedSuffix', lua)

    def test_creator_suffix_is_removed_from_logical_name(self):
        self.assertEqual(
            "TnH vs Rec 1 - Tipping Point",
            validate_maps.map_logical_name(
                "TnH vs Rec 1 - Tipping Point - T5S2"
            ),
        )
        self.assertEqual(
            "TnH vs Rec 1 - Tipping Point",
            validate_maps.map_logical_name(
                "TnH vs Rec 1 - Tipping Point - BTTF"
            ),
        )

    def test_lct_pack_one_debug_workflow_is_wired_and_opt_in(self):
        global_lua = (ROOT / "TTSLUA" / "global.ttslua").read_text()
        spawner_lua = (ROOT / "TTSLUA" / "battlemasterDynamicSpawner.ttslua").read_text()
        map_filter_lua = (ROOT / "TTSLUA" / "mapFilter.ttslua").read_text()
        start_menu_lua = (ROOT / "TTSLUA" / "startMenu.ttslua").read_text()
        ui_xml = (ROOT / "TTSJSON" / "ftc_base_ui.xml").read_text()

        default_start = map_filter_lua.index("DEFAULT_ENABLED_CREATORS = {")
        default_end = map_filter_lua.index("}", default_start)
        default_block = map_filter_lua[default_start:default_end]
        self.assertEqual(
            {
                "lct_ice_colony",
                "lct_mars_base",
                "battlemaster_armageddon_ruins",
                "battlemaster_imperia_fancy",
            },
            set(re.findall(r'"([^"]+)"', default_block)),
        )
        self.assertEqual("LCT - Ice Colony", validate_maps.MAP_CREATOR_DISPLAY_NAMES["map_crt_lct_ice_colony"])
        self.assertEqual("LCT - Mars Base", validate_maps.MAP_CREATOR_DISPLAY_NAMES["map_crt_lct_mars_base"])
        self.assertNotIn("map_crt_lct1", validate_maps.MAP_CREATOR_DISPLAY_NAMES)
        self.assertIn("LCT_MAT_RANDOMIZER_ENABLED = false", start_menu_lua)
        self.assertFalse(compile_script.LCT_MAT_RANDOMIZER_ENABLED)

        self.assertIn("debugPopulateBattlemasterLctPack1Cache", global_lua)
        self.assertIn('approvedOnly = false', global_lua)
        self.assertIn('onClick="debugPopulateBattlemasterLctPack1Cache"', ui_xml)
        self.assertIn("BM_SYNC_APPROVED_ONLY_OVERRIDE", spawner_lua)
        self.assertIn("BM_TERRAIN_PLATE_MESH_BASE_URL", spawner_lua)
        self.assertIn('battlemaster-rugged-" .. tostring(asset.plate) .. "-5mm-border.obj', spawner_lua)
        # Footprint shape is a theme-family contract: ordinary Battlemaster maps
        # are rugged/smooth states 1/2, while LCT prepends its bordered custom
        # texture and uses states 2/3 for the same rugged/smooth terrains.
        self.assertIn('BM_FOOTPRINT_PROFILE_BATTLEMASTER = "battlemaster-two-state"', spawner_lua)
        self.assertIn('BM_FOOTPRINT_PROFILE_LCT = "lct-three-state"', spawner_lua)
        self.assertIn('footprintProfile = "lct-three-state"', global_lua)
        self.assertIn("footprintProfile:", spawner_lua)
        self.assertIn("BM_RECONSTRUCTION_SCHEMA_VERSION = 2", spawner_lua)
        self.assertIn('objectState = buildTerrainAssetState(asset, "rugged", transform)', spawner_lua)
        self.assertIn('objectState.States = {["2"] = smoothState}', spawner_lua)
        self.assertIn('objectState = makeCommonObject("Custom_Model", transform, "")', spawner_lua)
        self.assertIn('objectState.States = {["2"] = ruggedState, ["3"] = smoothState}', spawner_lua)
        for shape_id in ("01-shortline", "02-smallrect", "03-longline", "04-bigrect", "05-triangle"):
            self.assertIn(f'plate="{shape_id}"', spawner_lua)
        # theme.t supplies LCT's custom state-1 floor texture; standard
        # Battlemaster footprints do not build a floor-plate state.
        self.assertIn("function themeFootprintDiffuseUrl()", spawner_lua)
        self.assertIn("DiffuseURL = themeFootprintDiffuseUrl()", spawner_lua)
        for config in battlemaster_import.LCT_PACK_1_SLOT_THEMES:
            self.assertIn(config["theme_id"], global_lua)

    def _synthetic_lct_composite_state(self):
        manifest_rows, issues = validate_maps.load_map_manifest(MANIFEST_PATH)
        self.assertEqual([], issues)
        pairs = sorted(battlemaster_import.source_bags_by_pair(manifest_rows))
        self.assertEqual(battlemaster_import.LCT_PACK_1_EXPECTED_PER_SLOT, len(pairs))

        archives = {}
        for config in battlemaster_import.LCT_PACK_1_SLOT_THEMES:
            layouts = []
            scripts = {}
            for pair in pairs:
                layout = {
                    "forcePairKey": pair,
                    "layoutKey": f"synthetic-{pair}-slot-{config['slot']}",
                    "chapterApprovedSlot": {"slotIndex": config["slot"]},
                }
                layouts.append(layout)
                scripts[battlemaster_import.layout_payload_key(layout)] = {
                    "script": 'objectJSONs = {\n  [[{"Name":"BlockSquare"}]],\n}\n',
                }
            archives[config["theme_id"]] = {
                "themeName": config["theme_name"],
                "reconstructionSchemaVersion": battlemaster_import.RECONSTRUCTION_SCHEMA_VERSION,
                "footprintProfile": battlemaster_import.FOOTPRINT_PROFILE_LCT,
                "layoutCatalog": {"layouts": layouts},
                "cardScriptCache": scripts,
            }
        return {"themeArchives": archives}, pairs

    def test_lct_composite_selects_exact_theme_for_each_layout_slot(self):
        state, pairs = self._synthetic_lct_composite_state()
        records = battlemaster_import.prepare_composite_layouts(
            state, battlemaster_import.LCT_PACK_1_SLOT_THEMES, pairs
        )

        self.assertEqual(45, len(records))
        expected_theme_by_slot = {
            config["slot"]: config["theme_id"]
            for config in battlemaster_import.LCT_PACK_1_SLOT_THEMES
        }
        counts = {}
        for record in records:
            counts[record["slot"]] = counts.get(record["slot"], 0) + 1
            self.assertEqual(expected_theme_by_slot[record["slot"]], record["theme_id"])
        self.assertEqual({1: 15, 2: 15, 3: 15}, counts)

    def test_lct_composite_rejects_an_incomplete_selected_slot(self):
        state, pairs = self._synthetic_lct_composite_state()
        ice_id = battlemaster_import.LCT_PACK_1_SLOT_THEMES[0]["theme_id"]
        state["themeArchives"][ice_id]["layoutCatalog"]["layouts"].pop()

        with self.assertRaisesRegex(ValueError, r"layout 1 has 14 map\(s\); expected 15"):
            battlemaster_import.prepare_composite_layouts(
                state, battlemaster_import.LCT_PACK_1_SLOT_THEMES, pairs
            )

    def test_lct_composite_rejects_stale_two_state_archive(self):
        state, pairs = self._synthetic_lct_composite_state()
        ice_id = battlemaster_import.LCT_PACK_1_SLOT_THEMES[0]["theme_id"]
        state["themeArchives"][ice_id]["footprintProfile"] = (
            battlemaster_import.FOOTPRINT_PROFILE_BATTLEMASTER
        )

        with self.assertRaisesRegex(ValueError, "expected 'lct-three-state'"):
            battlemaster_import.prepare_composite_layouts(
                state, battlemaster_import.LCT_PACK_1_SLOT_THEMES, pairs
            )

    def test_lct_composite_never_falls_back_to_the_live_cache(self):
        state, pairs = self._synthetic_lct_composite_state()
        state["layoutCatalog"] = state["themeArchives"][
            battlemaster_import.LCT_PACK_1_SLOT_THEMES[0]["theme_id"]
        ]["layoutCatalog"]
        state["cardScriptCache"] = state["themeArchives"][
            battlemaster_import.LCT_PACK_1_SLOT_THEMES[0]["theme_id"]
        ]["cardScriptCache"]
        state["themeArchives"] = {}

        with self.assertRaisesRegex(ValueError, "missing archived theme"):
            battlemaster_import.prepare_composite_layouts(
                state, battlemaster_import.LCT_PACK_1_SLOT_THEMES, pairs
            )

    def test_battlemaster_manifest_writer_keeps_repository_line_endings(self):
        row = {
            "deck_guid": "abcdef",
            "deck_name": "Take and Hold vs Take and Hold",
            "card_guid": "123456",
            "card_name": "TnH vs TnH 1 - Tipping Point - Test",
            "map_creator_tag": "map_crt_test",
            "map_type_tag": "map_type_comp",
            "creator_display": "Test",
            "eligible": "true",
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.csv"
            battlemaster_import.write_manifest(path, [row])
            contents = path.read_bytes()
        self.assertNotIn(b"\r\n", contents)
        self.assertTrue(contents.endswith(b"\n"))

    def test_creator_suffix_must_match_creator_tag(self):
        states = copy.deepcopy(self.object_states)
        card = find_guid(states, "0c8d39")
        card["Nickname"] = card["Nickname"].replace("T5S2", "BTTF")

        issues, _ = validate_maps.validate(states)
        matching = [i for i in issues if "0c8d39" in i.where and "nickname must end with" in i.message]
        self.assertEqual(1, len(matching))
        self.assertEqual(validate_maps.ERROR, matching[0].level)

    def test_manifest_creator_tag_mismatch_reports_card_guid(self):
        lines = MANIFEST_PATH.read_text().splitlines()
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "map_manifest.csv"
            manifest.write_text("\n".join(
                line.replace("map_crt_t5s2", "map_crt_wrong") if ",0c8d39," in line else line
                for line in lines
            ) + "\n")
            issues, _ = validate_maps.validate(self.object_states, manifest_path=manifest)

        matching = [i for i in issues if "0c8d39" in i.where and "map_creator_tag" in i.message]
        self.assertEqual(1, len(matching))
        self.assertEqual(validate_maps.ERROR, matching[0].level)

    def test_map_type_tag_is_required_and_matches_manifest(self):
        states = copy.deepcopy(self.object_states)
        card = find_guid(states, "0c8d39")
        card["Tags"].remove("map_type_comp")

        issues, _ = validate_maps.validate(states, require_map_tags=True)
        matching = [i for i in issues if "0c8d39" in i.where and "map_type" in i.message]
        self.assertTrue(matching)
        self.assertTrue(all(i.level == validate_maps.ERROR for i in matching))

    def test_objective_marker_tag_check_is_non_blocking(self):
        states = copy.deepcopy(self.object_states)
        card = inline_card_terrain(find_guid(states, "0c8d39"))
        card["LuaScript"] = card["LuaScript"].replace("obj_home_red", "obj_missing_home")

        issues, _ = validate_maps.validate(states, require_map_tags=True)
        matching = [i for i in issues
                    if "0c8d39" in i.where and "obj_tags" in i.message]
        self.assertEqual(1, len(matching))
        self.assertEqual(validate_maps.WARN, matching[0].level)
        self.assertIn("missing 1 obj_tags", matching[0].message)
        self.assertIn("obj_home_red", matching[0].message)

    def test_map_statistics_describe_current_inventory(self):
        manifest_rows, _ = validate_maps.load_map_manifest(MANIFEST_PATH)
        _, ctx = validate_maps.validate(self.object_states, require_map_tags=True)
        stats = validate_maps.map_statistics(ctx)

        expected_types = {}
        for row in manifest_rows:
            map_type = row["map_type_tag"].removeprefix(validate_maps.MAP_TYPE_TAG_PREFIX + "_")
            expected_types[map_type] = expected_types.get(map_type, 0) + 1

        # Packs may carry different names for one matchup slot (e.g. T5S2 keeps
        # the previous deployment of a layout GW has since changed), so the
        # distinct-name count follows the manifest; the slot count stays 15 x 3.
        logical_names = {
            row["card_name"].removesuffix(" - " + row["creator_display"]).strip().casefold()
            for row in manifest_rows
        }
        matchup_slots = {
            (row["deck_guid"], row["card_name"].split(" - ", 1)[0].rsplit(" ", 1)[1])
            for row in manifest_rows
        }
        self.assertEqual(len(manifest_rows), stats["cards"])
        self.assertEqual(len(logical_names), stats["logical_layouts"])
        self.assertEqual(45, len(matchup_slots))
        self.assertEqual(15, stats["source_containers"])
        self.assertEqual(expected_types, dict(stats["map_types"]))
        self.assertEqual(25, stats["mapped_matchups"])
        self.assertEqual(25, stats["total_matchups"])
        self.assertGreater(stats["terrain_total"], 0)

    def test_compile_summary_includes_map_statistics(self):
        issues, ctx = validate_maps.validate(self.object_states, require_map_tags=True)
        output = io.StringIO()
        old_warnings = list(compile_script.WARNINGS)
        compile_script.WARNINGS.clear()
        try:
            with contextlib.redirect_stdout(output):
                compile_script.print_summary(
                    "test", True, [], [], ctx, issues, 96, Path("preview.json"), None
                )
        finally:
            compile_script.WARNINGS[:] = old_warnings

        report = output.getvalue()
        self.assertIn("Map inventory", report)
        self.assertIn("Map creators", report)
        self.assertIn("Map types", report)
        self.assertIn("Map matchups", report)
        self.assertIn("Terrain payload", report)

    def test_missing_creator_tag_reports_card_guid(self):
        states = copy.deepcopy(self.object_states)
        card = find_guid(states, "0c8d39")
        card["Tags"] = ["map"]

        issues, _ = validate_maps.validate(states, require_map_tags=True)
        matching = [i for i in issues if "0c8d39" in i.where and "map_crt*" in i.message]
        self.assertEqual(1, len(matching))
        self.assertEqual(validate_maps.ERROR, matching[0].level)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            validate_maps.report(matching, None)
        self.assertIn("0c8d39", output.getvalue())

    def test_unlisted_map_card_is_manifest_error(self):
        lines = MANIFEST_PATH.read_text().splitlines()
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "map_manifest.csv"
            manifest.write_text("\n".join(line for line in lines if ",0c8d39," not in line) + "\n")
            issues, _ = validate_maps.validate(self.object_states, manifest_path=manifest)

        matching = [i for i in issues if "0c8d39" in i.where and "missing from map_manifest.csv" in i.message]
        self.assertEqual(1, len(matching))
        self.assertEqual(validate_maps.ERROR, matching[0].level)

    # --- runtime wiring: a map can pass the static/manifest checks yet still
    # break in-game unless every system that touches it is bound to the manifest.

    def _checks_with_startmenu(self, startmenu_lua):
        """Run every @check against the real save but a patched startMenu text."""
        ctx = validate_maps.build_context(copy.deepcopy(self.object_states),
                                          require_map_tags=True)
        ctx.startmenu_lua = startmenu_lua
        issues = []
        for fn in validate_maps.CHECKS:
            issues.extend(fn(ctx))
        return issues

    def test_every_source_bag_is_wired_into_all_runtime_systems(self):
        ctx = validate_maps.build_context(self.object_states, require_map_tags=True)
        bags = {c.deck_guid for c in ctx.cards if c.deck_guid}
        self.assertTrue(bags)
        # Matrix => Generate Mission reachable; random => return-to-bag / source
        # resolution; game-mode => hide-until-mode AND BACK TO SELECTION snapshot.
        self.assertLessEqual(bags, ctx.matrix_deck_guids())
        self.assertLessEqual(bags, ctx.random_deck_guids())
        self.assertLessEqual(bags, ctx.game_mode_object_guids())

    def test_all_25_matchups_have_a_dedicated_deck(self):
        ctx = validate_maps.build_context(self.object_states, require_map_tags=True)
        self.assertEqual(validate_maps._ALL_MATRIX_KEYS, ctx.deployment_matrix_keys())

    def test_back_to_selection_restores_source_bags(self):
        # captureRestorePoint snapshots getSelectionObjectGuids() == GAME_MODE_OBJECTS,
        # so a bag (and the cards inside it) is restored on undo only if it's listed.
        ctx = validate_maps.build_context(self.object_states, require_map_tags=True)
        bags = {c.deck_guid for c in ctx.cards if c.deck_guid}
        self.assertLessEqual(bags, ctx.game_mode_object_guids())

    def test_extracted_payloads_round_trip(self):
        """Every manifest card's terrain is extracted to data/maps/<guid>.lua,
        and splitting `head + payload` inverts the concat compile.py performs --
        the contract that keeps recompilation byte-identical."""
        rows, _ = validate_maps.load_map_manifest(MANIFEST_PATH)
        for row in rows:
            guid = row["card_guid"]
            card = find_guid(self.object_states, guid)
            self.assertIsNotNone(card, guid)
            head = card.get("LuaScript", "") or ""
            self.assertNotIn("objectJSONs = {", head,
                             f"{guid} terrain still inline (not extracted)")
            payload = validate_maps.read_map_payload(guid)
            self.assertIsNotNone(payload, f"missing payload file for {guid}")
            self.assertTrue(payload.startswith("objectJSONs = {"))
            rebuilt = head + payload
            idx = rebuilt.index("objectJSONs = {")
            self.assertEqual(head, rebuilt[:idx])
            self.assertEqual(payload, rebuilt[idx:])

    def test_extractor_ignores_non_map_scripts_with_payload_marker(self):
        save = {
            "ObjectStates": [{
                "GUID": "abc123",
                "Name": "BlockSquare",
                "LuaScript": 'local generated = "objectJSONs = {"',
            }]
        }
        payloads = extract_map_payloads.collect_payloads(save, {"0c8d39"})
        self.assertEqual({}, payloads)

    def test_extractor_includes_combat_patrol_pool(self):
        save = {
            "ObjectStates": [{
                "GUID": "fdf6e7",
                "Name": "Bag",
                "ContainedObjects": [{
                    "GUID": "9200fe",
                    "Name": "CardCustom",
                    "LuaScript": "head\nobjectJSONs = {\n  [[{}]],\n}\n",
                }],
            }]
        }
        payloads = extract_map_payloads.collect_payloads(save, set())
        self.assertIn("9200fe", payloads)
        self.assertTrue(payloads["9200fe"].startswith("objectJSONs = {"))

    def test_compile_reports_missing_required_payload(self):
        json_text = SAVE_PATH.read_text(encoding="utf-8")
        json_lines = json_text.splitlines()
        guid_entries, lua_line_idxs = [], []
        for i, line in enumerate(json_lines):
            m = compile_script.REGEX_JSON_GUID.search(line)
            if m:
                guid_entries.append((i, m.group(1)))
            if compile_script.REGEX_JSON_LUASCRIPT.search(line):
                lua_line_idxs.append(i)

        old_path = compile_script.PATH_MAPS
        with tempfile.TemporaryDirectory() as tmp:
            compile_script.PATH_MAPS = Path(tmp)
            try:
                _, missing = compile_script.inject_map_payloads(
                    json_lines, guid_entries, lua_line_idxs, {"9200fe"}
                )
            finally:
                compile_script.PATH_MAPS = old_path
        self.assertEqual(["9200fe"], missing)

    def test_self_excluded_loader_card_is_error(self):
        states = copy.deepcopy(self.object_states)
        find_guid(states, "0c8d39")["GMNotes"] = validate_maps.EXPECTED_GM_EXCLUDE
        issues, _ = validate_maps.validate(states, require_map_tags=True)
        matching = [i for i in issues if "0c8d39" in i.where and "GMNotes" in i.message]
        self.assertEqual(1, len(matching))
        self.assertEqual(validate_maps.ERROR, matching[0].level)

    def test_foreign_machinery_head_is_error(self):
        states = copy.deepcopy(self.object_states)
        card = inline_card_terrain(find_guid(states, "0c8d39"))
        blob = card["LuaScript"][card["LuaScript"].index("objectJSONs = {"):]
        card["LuaScript"] = "function loadMap() spawnBattlemasterObjectJSONs() end\n" + blob
        issues, _ = validate_maps.validate(states, require_map_tags=True)
        matching = [i for i in issues if "0c8d39" in i.where and "machinery differs" in i.message]
        self.assertEqual(1, len(matching))
        self.assertEqual(validate_maps.ERROR, matching[0].level)

    def test_unwired_bag_fails_matrix_random_and_game_mode(self):
        lua = (ROOT / "TTSLUA" / "startMenu.ttslua").read_text()
        patched = lua.replace('"6e0d78"', '"zzzzzz"')  # erase a source bag from startMenu
        errors = [i.message for i in self._checks_with_startmenu(patched)
                  if "6e0d78" in i.where and i.level == validate_maps.ERROR]
        self.assertTrue(any("deploymentMatrixDecks" in m for m in errors))
        self.assertTrue(any("randomDeploymentDecks" in m for m in errors))
        self.assertTrue(any("GAME_MODE_OBJECTS" in m for m in errors))

    def test_incomplete_matchup_matrix_is_error(self):
        lua = (ROOT / "TTSLUA" / "startMenu.ttslua").read_text()
        patched = lua.replace('["5_5"]', '["x_x"]')  # drop one matchup key
        issues = self._checks_with_startmenu(patched)
        self.assertTrue(any("5_5" in i.message and "dedicated deck" in i.message
                            and i.level == validate_maps.ERROR for i in issues))


if __name__ == "__main__":
    unittest.main()
