#!/usr/bin/env python3
"""
Unit tests for lib/common.py shared helpers.
"""

import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

# Add parent directory to path to import modules
sys.path.insert(0, str(Path(__file__).parent.parent))

from lib.common import (
    STATE_FILE, Logger, StateManager,
    create_symlink, get_dotfiles_dir, is_managed_symlink,
    prompt_user, remove_symlink,
)
from contextlib import redirect_stdout


class TestPromptUser(unittest.TestCase):
    """prompt_user handles force flag, input parsing, and reprompts."""

    def test_force_returns_true_without_prompting(self):
        with mock.patch('builtins.input') as mock_input:
            self.assertTrue(prompt_user("continue?", force=True))
            mock_input.assert_not_called()

    def test_accepts_y_yes_case_and_whitespace(self):
        for response in ('y', 'Y', 'yes', 'YES', '  yes  ', ' y\n'):
            with mock.patch('builtins.input', return_value=response):
                self.assertTrue(prompt_user("continue?"), f"failed on {response!r}")

    def test_accepts_n_no_case_and_whitespace(self):
        for response in ('n', 'N', 'no', 'NO', '  no  '):
            with mock.patch('builtins.input', return_value=response):
                self.assertFalse(prompt_user("continue?"), f"failed on {response!r}")

    def test_reprompts_on_invalid_input(self):
        responses = iter(['maybe', '', 'huh?', 'y'])
        with mock.patch('builtins.input', side_effect=lambda _: next(responses)):
            # Swallow the "Please answer 'y' or 'n'" reprompt noise
            with redirect_stderr(io.StringIO()), mock.patch('sys.stdout', new=io.StringIO()):
                self.assertTrue(prompt_user("continue?"))


class TestStateManagerClear(unittest.TestCase):
    """StateManager.clear removes the state file idempotently."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.state_file = Path(self.test_dir) / ".dotfiles-state"

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_clear_removes_existing_state_file(self):
        state = StateManager(state_file=self.state_file)
        state.add('dir', 'fish', Path('/home/.config/fish'), backup_created=False)
        state.save()
        self.assertTrue(self.state_file.exists())

        state.clear()

        self.assertFalse(self.state_file.exists())

    def test_clear_is_noop_when_state_file_missing(self):
        state = StateManager(state_file=self.state_file)
        self.assertFalse(self.state_file.exists())

        state.clear()

        self.assertFalse(self.state_file.exists())


class TestStateManagerMalformedJson(unittest.TestCase):
    """StateManager.load tolerates corrupt / unexpected state files."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.state_file = Path(self.test_dir) / ".dotfiles-state"

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_load_returns_empty_on_corrupt_json(self):
        self.state_file.write_text("{not json at all")

        state = StateManager(state_file=self.state_file)
        with redirect_stderr(io.StringIO()) as captured:
            records = state.load()

        self.assertEqual(records, [])
        self.assertIn("Could not parse state file", captured.getvalue())

    def test_load_returns_empty_when_installed_key_missing(self):
        self.state_file.write_text(json.dumps({'version': '1.0'}))

        state = StateManager(state_file=self.state_file)
        records = state.load()

        self.assertEqual(records, [])


    def _load_quietly(self):
        state = StateManager(state_file=self.state_file)
        with redirect_stderr(io.StringIO()) as captured:
            records = state.load()
        return records, captured.getvalue()

    def test_load_ignores_non_object_top_level(self):
        for payload in ([], [{'source': 'fish'}], "text", 3):
            self.state_file.write_text(json.dumps(payload))
            records, err = self._load_quietly()
            self.assertEqual(records, [], f"payload {payload!r}")
            self.assertIn("unexpected shape", err)

    def test_load_ignores_non_list_installed(self):
        self.state_file.write_text(json.dumps({'version': '1.1', 'installed': {}}))
        records, err = self._load_quietly()
        self.assertEqual(records, [])
        self.assertIn("unexpected shape", err)

    def test_load_skips_malformed_records_and_keeps_good_ones(self):
        good = {
            'type': 'dir', 'source': 'fish', 'destination': '/tmp/x/fish',
            'backup_created': False, 'backup_path': None, 'timestamp': 't',
        }
        # A 1.0-shaped record missing destination used to KeyError in migration.
        bad = [
            'not a dict',
            {'source': 'nvim', 'backup_created': True},
            {'destination': '/tmp/x/nvim'},
            {'source': 1, 'destination': '/tmp/x/nvim'},
        ]
        self.state_file.write_text(json.dumps({'version': '1.0', 'installed': bad + [good]}))
        records, err = self._load_quietly()
        self.assertEqual(records, [good])
        self.assertEqual(err.count("Skipping malformed state record"), len(bad))

    def test_prune_after_skipping_malformed_records_does_not_raise(self):
        self.state_file.write_text(json.dumps({'installed': [{'source': 'fish'}]}))
        state = StateManager(state_file=self.state_file)
        with redirect_stderr(io.StringIO()):
            state.load()
        self.assertEqual(state.prune({'fish'}, Path(self.test_dir)), [])


class TestClaudeSkillsMatchRepo(unittest.TestCase):
    """CLAUDE_SKILLS and claude/skills/ must list the same skills."""

    def test_tuple_matches_skill_directories(self):
        from lib.common import CLAUDE_SKILLS
        skills_dir = Path(__file__).parent.parent / 'claude' / 'skills'
        on_disk = {p.name for p in skills_dir.iterdir() if p.is_dir()}
        self.assertEqual(len(CLAUDE_SKILLS), len(set(CLAUDE_SKILLS)), "duplicate entries")
        self.assertEqual(set(CLAUDE_SKILLS) - on_disk, set(), "in tuple, no directory")
        self.assertEqual(on_disk - set(CLAUDE_SKILLS), set(), "directory not in tuple")

    def test_each_skill_has_skill_md(self):
        from lib.common import CLAUDE_SKILLS
        skills_dir = Path(__file__).parent.parent / 'claude' / 'skills'
        for name in CLAUDE_SKILLS:
            self.assertTrue((skills_dir / name / 'SKILL.md').is_file(), name)


class TestStateManagerEnvOverride(unittest.TestCase):
    """StateManager respects DOTFILES_STATE_FILE env var for isolation."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_env_var_overrides_default_path(self):
        override = Path(self.test_dir) / "scratch-state"
        with mock.patch.dict('os.environ', {'DOTFILES_STATE_FILE': str(override)}):
            state = StateManager()
            self.assertEqual(state.state_file, override)
            state.add('dir', 'fish', Path('/anywhere'), backup_created=False)
            state.save()

        self.assertTrue(override.exists())

    def test_explicit_arg_wins_over_env_var(self):
        env_path = Path(self.test_dir) / "env-state"
        explicit = Path(self.test_dir) / "explicit-state"
        with mock.patch.dict('os.environ', {'DOTFILES_STATE_FILE': str(env_path)}):
            state = StateManager(state_file=explicit)
            self.assertEqual(state.state_file, explicit)


class TestStateManagerDedup(unittest.TestCase):
    """StateManager.save deduplicates records by destination, newest wins."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.state_file = Path(self.test_dir) / ".dotfiles-state"

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_duplicate_destinations_are_merged_keeping_latest(self):
        state = StateManager(state_file=self.state_file)
        dest = Path('/home/.config/fish')
        state.add('dir', 'fish', dest, backup_created=False)
        state.add('dir', 'fish', dest, backup_created=True)
        state.save()

        records = StateManager(state_file=self.state_file).load()

        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]['backup_created'])


class TestStateMigration(unittest.TestCase):
    """load() upgrades 1.0 records to 1.1 by recording the discovered backup."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.root = Path(self.test_dir)
        self.state_file = self.root / ".dotfiles-state"

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def _write_v10(self, records):
        self.state_file.write_text(json.dumps({'version': '1.0', 'installed': records}))

    def test_backup_created_record_gets_newest_backup_path(self):
        dest = self.root / 'fish'
        (self.root / 'fish.bak').mkdir()
        (self.root / 'fish.bak.1').mkdir()
        self._write_v10([{
            'type': 'dir', 'source': 'fish',
            'destination': str(dest), 'backup_created': True,
        }])

        state = StateManager(state_file=self.state_file)
        records = state.load()

        self.assertIs(records, state.installations)
        self.assertEqual(records[0]['backup_path'], str(self.root / 'fish.bak.1'))
        self.assertTrue(records[0]['backup_created'])

    def test_records_without_a_findable_backup_get_none(self):
        self._write_v10([
            {'type': 'dir', 'source': 'fish',
             'destination': str(self.root / 'fish'), 'backup_created': True},
            {'type': 'dir', 'source': 'mise',
             'destination': str(self.root / 'mise'), 'backup_created': False},
        ])
        # A stray .bak next to a record that took no backup is not claimed.
        (self.root / 'mise.bak').mkdir()

        records = StateManager(state_file=self.state_file).load()

        self.assertIsNone(records[0]['backup_path'])
        self.assertIsNone(records[1]['backup_path'])

    def test_v11_records_are_left_alone(self):
        recorded = str(self.root / 'fish.bak')
        self.state_file.write_text(json.dumps({'version': '1.1', 'installed': [{
            'type': 'dir', 'source': 'fish', 'destination': str(self.root / 'fish'),
            'backup_created': True, 'backup_path': recorded,
        }]}))
        # A newer-looking backup on disk must not override the recorded one.
        (self.root / 'fish.bak.3').mkdir()

        records = StateManager(state_file=self.state_file).load()

        self.assertEqual(records[0]['backup_path'], recorded)

    def test_saved_file_holds_only_v11_records(self):
        dest = self.root / 'gitconfig'
        (self.root / 'gitconfig.bak').write_text('old')
        self._write_v10([{
            'type': 'file', 'source': 'gitconfig',
            'destination': str(dest), 'backup_created': True,
        }])

        state = StateManager(state_file=self.state_file)
        state.load()
        state.save()

        saved = json.loads(self.state_file.read_text())
        self.assertEqual(saved['version'], '1.1')
        self.assertEqual(saved['installed'][0]['backup_path'], str(self.root / 'gitconfig.bak'))

    def test_parse_failure_reported_through_logger(self):
        self.state_file.write_text("{not json")
        out = io.StringIO()
        with redirect_stdout(out):
            records = StateManager(state_file=self.state_file).load(Logger(verbose=False))

        self.assertEqual(records, [])
        self.assertIn("Could not parse state file", out.getvalue())


class TestStatePrune(unittest.TestCase):
    """prune() forgets records for removed sources that uninstall can't act on."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.root = Path(self.test_dir)
        self.dotfiles_dir = self.root / 'dotfiles'
        self.dotfiles_dir.mkdir()
        self.state = StateManager(state_file=self.root / '.dotfiles-state')

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_drops_unconfigured_source_without_symlink(self):
        self.state.add('dir', 'fish', self.root / 'fish', backup_created=False)
        self.state.add('dir', 'launchd', self.root / 'LaunchAgents', backup_created=False)

        orphaned = self.state.prune({'fish'}, self.dotfiles_dir)

        self.assertEqual([r['source'] for r in self.state.installations], ['fish'])
        self.assertEqual(orphaned, [])

    def test_keeps_unconfigured_source_whose_symlink_remains(self):
        # The source dir is gone from the repo, but the link (now dangling)
        # still points into it: uninstall needs the record to remove it and
        # to restore the backup taken when it was installed.
        dest = self.root / 'LaunchAgents'
        dest.symlink_to(self.dotfiles_dir / 'launchd')
        self.state.add(
            'dir', 'launchd', dest, backup_created=True,
            backup_path=self.root / 'LaunchAgents.bak',
        )

        orphaned = self.state.prune({'fish'}, self.dotfiles_dir)

        self.assertEqual(len(self.state.installations), 1)
        self.assertEqual(orphaned[0]['source'], 'launchd')


class TestStateFileLocation(unittest.TestCase):
    """The default state file sits at the root of the dotfiles repo."""

    def test_default_state_file_is_in_dotfiles_dir(self):
        self.assertEqual(STATE_FILE, get_dotfiles_dir() / '.dotfiles-state')


class TestGetDotfilesDir(unittest.TestCase):
    """get_dotfiles_dir resolves to an absolute path at the repo root."""

    def test_returns_absolute_path_to_repo_root(self):
        result = get_dotfiles_dir()

        self.assertTrue(result.is_absolute())
        self.assertTrue((result / 'lib' / 'common.py').exists())


class TestCreateSymlinkFailures(unittest.TestCase):
    """create_symlink validates inputs and handles dry-run."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.root = Path(self.test_dir)
        self.logger = Logger(verbose=False)

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_returns_false_when_source_missing(self):
        source = self.root / "does-not-exist"
        dest = self.root / "dest"

        with redirect_stderr(io.StringIO()):
            result = create_symlink(source, dest, dry_run=False, logger=self.logger)

        self.assertFalse(result)
        self.assertFalse(dest.exists())
        self.assertFalse(dest.is_symlink())

    def test_creates_parent_directories_as_needed(self):
        source = self.root / "source"
        source.mkdir()
        dest = self.root / "nested" / "deeper" / "dest"

        result = create_symlink(source, dest, dry_run=False, logger=self.logger)

        self.assertTrue(result)
        self.assertTrue(dest.is_symlink())
        self.assertTrue(dest.parent.is_dir())

    def test_dry_run_returns_true_without_creating_symlink(self):
        source = self.root / "source"
        source.mkdir()
        dest = self.root / "dest"

        result = create_symlink(source, dest, dry_run=True, logger=self.logger)

        self.assertTrue(result)
        self.assertFalse(dest.exists())
        self.assertFalse(dest.is_symlink())

    def test_dry_run_does_not_create_parent_directories(self):
        source = self.root / "source"
        source.mkdir()
        dest = self.root / "nested" / "deeper" / "dest"

        result = create_symlink(source, dest, dry_run=True, logger=self.logger)

        self.assertTrue(result)
        self.assertFalse(dest.parent.exists())
        self.assertFalse((self.root / "nested").exists())


class TestRemoveSymlinkSafety(unittest.TestCase):
    """remove_symlink refuses non-symlinks and links outside dotfiles_dir."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.root = Path(self.test_dir)
        self.dotfiles_dir = self.root / "dotfiles"
        self.dotfiles_dir.mkdir()
        self.outside_dir = self.root / "outside"
        self.outside_dir.mkdir()
        self.logger = Logger(verbose=False)

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_refuses_non_symlink(self):
        regular = self.root / "regular"
        regular.mkdir()

        with redirect_stderr(io.StringIO()):
            result = remove_symlink(regular, self.dotfiles_dir,
                                    dry_run=False, logger=self.logger)

        self.assertFalse(result)
        self.assertTrue(regular.exists())

    def test_refuses_symlink_pointing_outside_dotfiles(self):
        link = self.root / "link"
        link.symlink_to(self.outside_dir)

        with redirect_stderr(io.StringIO()):
            result = remove_symlink(link, self.dotfiles_dir,
                                    dry_run=False, logger=self.logger)

        self.assertFalse(result)
        self.assertTrue(link.is_symlink())

    def test_dry_run_returns_true_without_removing(self):
        target = self.dotfiles_dir / "item"
        target.mkdir()
        link = self.root / "link"
        link.symlink_to(target)

        result = remove_symlink(link, self.dotfiles_dir,
                                dry_run=True, logger=self.logger)

        self.assertTrue(result)
        self.assertTrue(link.is_symlink())


class TestIsManagedSymlinkEdgeCases(unittest.TestCase):
    """is_managed_symlink handles relative targets and non-symlink inputs."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.root = Path(self.test_dir).resolve()
        self.dotfiles_dir = self.root / "dotfiles"
        self.dotfiles_dir.mkdir()
        (self.dotfiles_dir / "fish").mkdir()
        self.outside_dir = self.root / "outside"
        self.outside_dir.mkdir()

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_relative_symlink_into_dotfiles_is_managed(self):
        link = self.root / "fish-link"
        # Relative target: ../dotfiles/fish from self.root
        link.symlink_to(Path("dotfiles") / "fish")

        self.assertTrue(is_managed_symlink(link, self.dotfiles_dir))

    def test_symlink_outside_dotfiles_is_not_managed(self):
        link = self.root / "outside-link"
        link.symlink_to(self.outside_dir)

        self.assertFalse(is_managed_symlink(link, self.dotfiles_dir))

    def test_regular_file_is_not_managed(self):
        regular = self.root / "regular.txt"
        regular.write_text("hello")

        self.assertFalse(is_managed_symlink(regular, self.dotfiles_dir))

    def test_regular_directory_is_not_managed(self):
        regular = self.root / "regular-dir"
        regular.mkdir()

        self.assertFalse(is_managed_symlink(regular, self.dotfiles_dir))

    def test_sibling_prefix_directory_is_not_managed(self):
        # A naive str.startswith check treats /.../dotfiles-old/fish as being
        # "under" /.../dotfiles. is_relative_to rejects that correctly.
        sibling = self.root / "dotfiles-old"
        sibling.mkdir()
        (sibling / "fish").mkdir()
        link = self.root / "fish-link"
        link.symlink_to(sibling / "fish")

        self.assertFalse(is_managed_symlink(link, self.dotfiles_dir))

    def test_absolute_target_with_parent_segments_outside_repo_is_not_managed(self):
        # Lexically this starts with dotfiles/, but resolving ``..`` escapes the
        # repository.  Treating it as managed would let uninstall remove a
        # user-owned symlink.
        link = self.root / "escaped-link"
        link.symlink_to(self.dotfiles_dir / ".." / "outside")

        self.assertFalse(is_managed_symlink(link, self.dotfiles_dir))


if __name__ == '__main__':
    unittest.main()
