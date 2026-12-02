#!/usr/bin/env python3
"""
Dotfiles installation script - creates symlinks for configuration files and directories.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

# Import from lib.common
from lib.common import (
    CONFIG_DIRS, CONFIG_FILES, Logger, StateManager,
    build_arg_parser, get_dotfiles_dir, backup_path, create_symlink,
    is_managed_symlink, symlink_target, run_main,
)


def process_item(
    source_name: str,
    dest: Path,
    kind: str,
    dotfiles_dir: Path,
    state: StateManager,
    args: argparse.Namespace,
    logger: Logger,
    counters: dict[str, int],
) -> None:
    """Process a single config item: validate, backup if needed, and create symlink."""
    source = dotfiles_dir / source_name

    logger.header(f"Installing {source_name}...")
    logger.debug(f"Processing {kind}: {source_name}")
    logger.debug(f"  Source: {source}")
    logger.debug(f"  Destination: {dest}")

    # Validate source exists and is the right type. Triggers only when the
    # repo itself is broken (sources are checked into git), so a single
    # combined message is fine.
    if (
        not source.exists()
        or (kind == 'dir' and not source.is_dir())
        or (kind == 'file' and not source.is_file())
    ):
        logger.error(f"Source {kind} missing or wrong type: {source}", indent=True)
        counters['errors'] += 1
        return

    backup = None

    # Check destination status
    if dest.exists() or dest.is_symlink():
        if is_managed_symlink(dest, dotfiles_dir):
            target = symlink_target(dest)
            if target == source.resolve():
                logger.debug(f"Already installed: {source_name}")
                logger.info("Skipped (already installed)", indent=True)
                counters['skipped'] += 1
                return
            else:
                # Managed symlink pointing at a different source (e.g. a
                # renamed directory in this repo). Safe to remove without a
                # backup: it points inside our own dotfiles dir.
                logger.warning(f"Symlink points to different location: {dest} -> {target}; relinking", indent=True)
                if not args.dry_run:
                    dest.unlink()

        if dest.exists() and not dest.is_symlink():
            if kind == 'dir' and dest.is_file():
                logger.error("Destination is a file, cannot replace with directory", indent=True)
                counters['errors'] += 1
                return

            if kind == 'file' and dest.is_dir():
                logger.error("Destination is a directory, cannot replace with file", indent=True)
                counters['errors'] += 1
                return

            backup = backup_path(dest, dry_run=args.dry_run, logger=logger)
            if backup:
                counters['backed_up'] += 1
                label = "directory" if kind == 'dir' else "file"
                logger.success(f"Backed up existing {label}", indent=True)

        elif dest.is_symlink() and not dest.exists():
            logger.warning("Removing broken symlink", indent=True)
            if not args.dry_run:
                dest.unlink()

    # Create symlink (create_symlink logs the debug line itself)
    if create_symlink(source, dest, dry_run=args.dry_run, logger=logger):
        logger.success("Created symlink", indent=True)
        counters['installed'] += 1
        if not args.dry_run:
            state.add(kind, source_name, dest, backup_path=backup)
    else:
        counters['errors'] += 1


def _ensure_mode(path: Path, mode: int, label: str, dry_run: bool, logger: Logger) -> bool:
    """chmod `path` to `mode` unless it already has it. Returns True if changed.

    Follows symlinks, so a linked ~/.ssh/config is fixed at its target.
    """
    current = os.stat(path).st_mode & 0o777
    if current == mode:
        return False

    logger.debug(f"Fixing {label} permissions: {current:03o} -> {mode:03o}")
    if not dry_run:
        os.chmod(path, mode)
    logger.success(f"Set {label} permissions to {mode:03o}", indent=True)
    return True


def _chmod_600(path: Path, label: str, dry_run: bool, logger: Logger) -> bool:
    """chmod a single file to 600 unless it already is. Returns True if changed."""
    # is_file() follows symlinks and is True only when the link resolves,
    # so a broken symlink won't raise FileNotFoundError here.
    if not path.is_file():
        return False
    return _ensure_mode(path, 0o600, label, dry_run, logger)


def fix_ssh_permissions(ssh_dir: Path, dry_run: bool, logger: Logger) -> None:
    """Ensure ~/.ssh is 700, and config plus any private key is 600.

    No-op for anything already correct.
    """
    if not ssh_dir.exists():
        return

    _ensure_mode(ssh_dir, 0o700, "~/.ssh directory", dry_run, logger)
    _chmod_600(ssh_dir / 'config', '~/.ssh/config', dry_run, logger)

    # Private keys: id_* without a .pub suffix. ssh refuses a key that is
    # group- or world-readable, and the executable bit some of these have
    # picked up over the years is just noise.
    for key in sorted(ssh_dir.glob('id_*')):
        if key.suffix == '.pub':
            continue
        _chmod_600(key, f"~/.ssh/{key.name}", dry_run, logger)


def generate_zellij_config(
    zellij_config_dir: Path, dry_run: bool, logger: Logger
) -> str | None:
    """Regenerate zellij config.kdl from config.shared.kdl + optional config.local.kdl.

    Returns a short 'shared' or 'shared + local' description when it generated,
    or None if zellij isn't installed (no dir) or the shared file is missing.
    """
    zellij_config = zellij_config_dir / 'config.kdl'
    zellij_shared = zellij_config_dir / 'config.shared.kdl'
    zellij_local = zellij_config_dir / 'config.local.kdl'

    if not (zellij_config_dir.exists() and zellij_shared.exists()):
        return None

    logger.debug("Generating zellij config.kdl from shared + local...")
    if not dry_run:
        content = zellij_shared.read_text()
        if zellij_local.exists():
            if not content.endswith('\n'):
                content += '\n'
            content += '// Machine-specific overrides from config.local.kdl\n'
            content += zellij_local.read_text()
        zellij_config.write_text(content)
    detail = "shared + local" if zellij_local.exists() else "shared"
    logger.success(f"Generated zellij/config.kdl from {detail}", indent=True)
    return detail


def install_brewfile(
    dotfiles_dir: Path, args: argparse.Namespace, logger: Logger
) -> bool:
    """Install Brewfile packages idempotently.

    Skips silently when brew is unavailable, the opt-out flag/env is set,
    or the Brewfile is already satisfied. Never runs `cleanup`, so packages
    present on the machine but absent from the Brewfile are left alone.
    Both bundle calls pass --no-upgrade: without it `check` fails whenever a
    listed formula is merely outdated, and `install` then upgrades it, which
    is not what an additive, install-what-is-missing step should do.
    Returns False only when an attempted bundle installation fails.
    """
    if args.skip_brew or os.environ.get('DOTFILES_SKIP_BREW'):
        logger.info("Skipping Brewfile (opt-out set)")
        return True

    brewfile = dotfiles_dir / 'Brewfile'
    if not brewfile.exists():
        logger.debug("No Brewfile found, skipping")
        return True

    if shutil.which('brew') is None:
        logger.info("brew not found on PATH, skipping Brewfile")
        return True

    logger.header("Checking Brewfile...")
    check = subprocess.run(
        ['brew', 'bundle', 'check', '--no-upgrade', f'--file={brewfile}'],
        capture_output=True, text=True,
    )
    if check.returncode == 0:
        logger.success("Brewfile dependencies already satisfied", indent=True)
        return True

    install_cmd = ['brew', 'bundle', 'install', '--no-upgrade', f'--file={brewfile}']
    if args.dry_run:
        logger.info(f"Would run: {' '.join(install_cmd)}", indent=True)
        return True

    logger.info("Installing missing Brewfile packages...", indent=True)
    if args.verbose:
        result = subprocess.run(install_cmd)
    else:
        result = subprocess.run(install_cmd, capture_output=True, text=True)
        if result.returncode != 0:
            sys.stdout.write(result.stdout or '')
            sys.stderr.write(result.stderr or '')

    if result.returncode == 0:
        logger.success("Brewfile installed", indent=True)
        return True
    else:
        logger.error(f"brew bundle exited with status {result.returncode}", indent=True)
        return False


def print_summary(
    total: int,
    counters: dict[str, int],
    generated: list[str],
    dry_run: bool,
    logger: Logger,
) -> None:
    """Print the installation summary and, after real installs, next steps."""
    print()
    print("=" * 60)
    logger.info("Installation Summary:")
    print(f"  Total items:     {total}")
    print(f"  Installed:       {counters['installed']}")
    print(f"  Skipped:         {counters['skipped']}")
    print(f"  Backed up:       {counters['backed_up']}")
    print(f"  Generated:       {len(generated)}")
    if generated:
        for item in generated:
            print(f"    - {item}")
    if counters['errors'] > 0:
        print(f"  Errors:          {counters['errors']}")
    print("=" * 60)

    if dry_run:
        print()
        logger.info("This was a DRY RUN - no changes were made")

    if counters['installed'] > 0 and not dry_run:
        print()
        logger.success("Installation complete!")
        print()
        logger.info("Next steps:")
        print("  - Restart your shell or run: exec $SHELL")
        print("  - Open nvim to initialize plugins (first run)")
        print("  - Auto-generated files (fish_variables) will be created automatically")


def main() -> None:
    """Main installation logic"""
    parser = build_arg_parser(
        description='Install dotfiles via symlinks',
        epilog="""
Examples:
  ./install.py                    # Install dotfiles
  ./install.py --dry-run          # Preview changes without executing
  ./install.py --verbose          # Show detailed output
  ./install.py --force            # Accepted for symmetry; install never prompts
  ./install.py --dry-run --verbose # Combine flags
        """,
        include_skip_brew=True,
    )
    args = parser.parse_args()

    # Initialize logger and state manager
    logger = Logger(verbose=args.verbose)
    state = StateManager()

    # Get dotfiles directory
    dotfiles_dir = get_dotfiles_dir()
    logger.debug(f"Dotfiles directory: {dotfiles_dir}")

    # Preserve existing installation records for items that are already
    # installed, and forget records for
    # sources this repo no longer has, unless their symlink is still in place
    # for uninstall to remove.
    state.load(logger)
    orphaned = state.prune(set(CONFIG_DIRS) | set(CONFIG_FILES), dotfiles_dir)
    for record in orphaned:
        logger.warning(
            f"{record['source']} is no longer configured, but {record['destination']} "
            "still links into this repo; kept in state so uninstall.py can remove it"
        )

    if args.dry_run:
        logger.info("DRY RUN MODE - No changes will be made")
        print()

    # Pre-flight checks
    logger.debug("Running pre-flight checks...")

    # Ensure ~/.config exists
    config_dir = Path.home() / '.config'
    if not config_dir.exists():
        logger.info(f"Creating {config_dir}")
        if not args.dry_run:
            config_dir.mkdir(parents=True, exist_ok=True)

    # Counters for summary
    total = len(CONFIG_DIRS) + len(CONFIG_FILES)
    counters = {'installed': 0, 'skipped': 0, 'backed_up': 0, 'errors': 0}
    generated = []

    print()
    logger.info(f"Installing {total} items...")
    print()

    # Process directories and files
    for source_name, dest in CONFIG_DIRS.items():
        process_item(source_name, dest, 'dir', dotfiles_dir, state, args, logger, counters)

    for source_name, dest in CONFIG_FILES.items():
        process_item(source_name, dest, 'file', dotfiles_dir, state, args, logger, counters)

    # Special handling for SSH: ensure ~/.ssh permissions are correct
    fix_ssh_permissions(Path.home() / '.ssh', args.dry_run, logger)

    # Special handling for zellij: always regenerate config.kdl from shared + local
    zellij_detail = generate_zellij_config(
        Path.home() / '.config' / 'zellij', args.dry_run, logger
    )
    if zellij_detail:
        generated.append(f"zellij/config.kdl ({zellij_detail})")

    # Install Brewfile packages (idempotent, opt-out friendly)
    if not install_brewfile(dotfiles_dir, args, logger):
        counters['errors'] += 1

    # Save state file
    if not args.dry_run:
        logger.debug(f"Saving state to {state.state_file}")
        state.save()

    print_summary(total, counters, generated, args.dry_run, logger)

    if counters['errors'] > 0:
        print()
        logger.error(f"Installation completed with {counters['errors']} error(s)")
        sys.exit(1)

    sys.exit(0)


if __name__ == '__main__':
    run_main(main, 'Installation')
