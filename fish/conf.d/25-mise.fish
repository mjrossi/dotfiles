# mise, split by shell type, which is mise's own recommended setup.
#
# Homebrew's mise ships /opt/homebrew/share/fish/vendor_conf.d/mise-activate.fish,
# which runs `mise activate fish | source` in every fish process unless
# MISE_FISH_AUTO_ACTIVATE is "0". That activation (`mise activate` plus the
# first `hook-env`) was ~66 of the ~70ms each shell took to start, and
# non-interactive shells paid it too -- every `fish -c`, every `:!` and
# vim.fn.system() from Neovim. Fish sources all of the user's conf.d before
# any vendor_conf.d, so setting the variable here always beats that snippet.
# It is set global rather than exported, so it only affects this process;
# child shells read this file again and make their own choice.
#
#   interactive      full activation: PATH plus mise [env] values, updated on
#                    every prompt and directory change.
#   non-interactive  just the shims directory on PATH. Tools still resolve to
#                    the version mise would pick for the current directory,
#                    but mise [env] values (MISE_ENV and the like) are not set
#                    unless inherited from an activated parent shell.
#
# Runs after 10-paths.fish, so mise's paths land ahead of ~/.local/bin and
# Homebrew either way. The shims line needs --move: a shell that inherits a
# PATH (fish -c under fish -c, a shell spawned by Neovim) already has the
# shims on it, 00-homebrew.fish has just moved Homebrew back to the front,
# and without --move fish_add_path would leave the shims behind it.
set -g MISE_FISH_AUTO_ACTIVATE 0

if status is-interactive
    if command -q mise
        mise activate fish | source
    end
else
    # Same lookup order mise itself uses for its data directory.
    set -l mise_data $HOME/.local/share/mise
    if set -q MISE_DATA_DIR
        set mise_data $MISE_DATA_DIR
    else if set -q XDG_DATA_HOME
        set mise_data $XDG_DATA_HOME/mise
    end
    fish_add_path --global --move --path $mise_data/shims
end
