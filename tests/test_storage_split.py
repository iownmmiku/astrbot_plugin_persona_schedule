"""Edit snapshots live in their own file; ordinary saves leave it alone."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_schedule import Store
import test_workbench
from astrbot_plugin_persona_schedule.backups import create_backup
from astrbot_plugin_persona_schedule.core import HISTORY_FILE


class StorageSplitTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_workbench.WorkbenchTests.asyncSetUp
    asyncTearDown = test_workbench.WorkbenchTests.asyncTearDown
    save_day = test_workbench.WorkbenchTests.save_day

    def files(self):
        root = Path(self.temp.name)
        state = json.loads((root / "state.json").read_text(encoding="utf-8"))
        history_path = root / HISTORY_FILE
        history = json.loads(history_path.read_text(encoding="utf-8")) if history_path.exists() else None
        return state, history

    async def test_snapshots_are_kept_out_of_the_main_state_file(self):
        await self.save_day("一")
        state, history = self.files()
        self.assertNotIn("edit_history", state)
        self.assertEqual(len(history["traveler"]), 1)
        reloaded = Store(self.temp.name)
        self.assertEqual(reloaded.data["edit_history"], self.plugin.store.data["edit_history"])

    async def test_ordinary_saves_do_not_rewrite_snapshots(self):
        await self.save_day("一")
        store = self.plugin.store
        with patch.object(store, "_write_history", wraps=store._write_history) as write:
            store.save()
            store.log("普通日志")
            write.assert_not_called()
            await self.save_day("二")
            write.assert_called_once()
        self.assertEqual(len(self.files()[1]["traveler"]), 2)
        self.assertGreater(store.storage_metrics()["history_bytes"], 0)

    async def test_inline_history_from_older_versions_moves_out_on_start(self):
        await self.save_day("一")
        state, history = self.files()
        root = Path(self.temp.name)
        (root / "state.json").write_text(json.dumps({**state, "edit_history": history}, ensure_ascii=False),
                                         encoding="utf-8")
        (root / HISTORY_FILE).unlink()
        reloaded = Store(self.temp.name)
        self.assertEqual(reloaded.data["edit_history"], history)
        state, moved = self.files()
        self.assertNotIn("edit_history", state)
        self.assertEqual(moved, history)

    async def test_damaged_snapshot_file_is_kept_aside_and_never_blocks_start(self):
        await self.save_day("一")
        root = Path(self.temp.name)
        (root / HISTORY_FILE).write_text("{broken", encoding="utf-8")
        reloaded = Store(self.temp.name)
        self.assertNotIn("edit_history", reloaded.data)
        self.assertEqual(reloaded.data["personas"].keys(), self.plugin.store.data["personas"].keys())
        self.assertEqual(len(list(root.glob("edit_history.corrupt-*.json"))), 1)

    async def test_failed_main_write_rolls_back_and_rewrites_snapshots_next_time(self):
        await self.save_day("一")
        store = self.plugin.store
        original = Path.write_bytes

        def fail_main(path, content):
            if path.name == "state.tmp":
                raise OSError("disk fixture")
            return original(path, content)

        with patch.object(Path, "write_bytes", fail_main), self.assertRaises(OSError):
            await self.save_day("二")
        self.assertEqual(len(store.data["edit_history"]["traveler"]), 1)
        store.save()
        self.assertEqual(len(self.files()[1]["traveler"]), 1)

    async def test_backups_still_carry_snapshots(self):
        await self.save_day("一")
        backup = create_backup(self.plugin.store)
        path = Path(self.temp.name) / "backups" / backup["id"]
        data = json.loads(path.read_text(encoding="utf-8"))["data"]
        self.assertEqual(len(data["edit_history"]["traveler"]), 1)


class FreshStoreTests(unittest.TestCase):
    def test_fresh_install_has_no_snapshot_file_until_an_edit(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            store.save()
            self.assertFalse((Path(root) / HISTORY_FILE).exists())


if __name__ == "__main__":
    unittest.main()
