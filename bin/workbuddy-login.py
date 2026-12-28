"""Interactive official CLI login, using exactly the entry selected by the hub."""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import hub


def main():
    node, cli = hub.find_node(), hub.find_workbuddy_cli()
    native = bool(cli and cli.lower().endswith('.exe'))
    if not cli or (not native and not node):
        raise SystemExit('CodeBuddy CLI or Node.js is missing.')
    dist = os.path.abspath(os.path.join(os.path.dirname(cli), '..', 'dist'))
    if not native and not os.path.isfile(os.path.join(dist, 'codebuddy.js')):
        raise SystemExit('Full CLI with login TUI is required; desktop lite cannot log in.')
    env = hub.child_env()
    for key in ('CODEBUDDY_FORCE_LITE_WB_BUNDLE', 'CODEBUDDY_FORCE_HEADLESS_BUNDLE'):
        env.pop(key, None)
    print('Complete the official CLI login. If already in chat, type /login.')
    print('After login, exit with /exit, then retry ask_workbuddy in a new hub session.')
    return subprocess.call([cli] if native else [node, cli], cwd=hub.HUB_DIR, env=env)


if __name__ == '__main__':
    sys.exit(main())
