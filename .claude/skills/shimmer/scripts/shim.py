#!/usr/bin/env python3
"""
Shimmer - Reflect your shell prompt into Claude Code's status line.

Your terminal prompt is your digital signature. This tool translates it
into Claude Code's statusLine format, preserving your identity across tools.

Usage: shim.py <command> [options]
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Optional

# Bash PS1 escape sequences -> Claude Code statusLine tokens
BASH_ESCAPES = {
    r'\u': '{user}',
    r'\h': '{hostname}',
    r'\H': '{hostname}',
    r'\w': '{cwd}',
    r'\W': '{cwd_basename}',
    r'\$': '$',
    r'\t': '{time}',
    r'\T': '{time_12}',
    r'\@': '{time_12}',
    r'\A': '{time}',
    r'\d': '{date}',
    r'\j': '{jobs}',
    r'\!': '{history_num}',
    r'\#': '{command_num}',
    r'\\': '\\',
}

# Zsh prompt escapes -> Claude Code statusLine tokens
ZSH_ESCAPES = {
    '%n': '{user}',
    '%m': '{hostname}',
    '%M': '{hostname}',
    '%~': '{cwd}',
    '%/': '{cwd}',
    '%d': '{cwd}',
    '%.': '{cwd_basename}',
    '%c': '{cwd_basename}',
    '%C': '{cwd_basename}',
    '%#': '$',
    '%T': '{time}',
    '%t': '{time_12}',
    '%@': '{time_12}',
    '%*': '{time}',
    '%D': '{date}',
    '%W': '{date}',
    '%j': '{jobs}',
    '%!': '{history_num}',
    '%%': '%',
}

# Fish prompt patterns -> Claude Code statusLine tokens
FISH_PATTERNS = [
    (r'\$USER', '{user}'),
    (r'\(whoami\)', '{user}'),
    (r'whoami', '{user}'),
    (r'\$hostname', '{hostname}'),
    (r'\(hostname\s*-s?\)', '{hostname}'),
    (r'\(hostname\)', '{hostname}'),
    (r'hostname\b', '{hostname}'),
    (r'\(prompt_pwd\)', '{cwd}'),
    (r'prompt_pwd', '{cwd}'),
    (r'\$PWD', '{cwd}'),
    (r'\(pwd\)', '{cwd}'),
    (r'\(basename\s+\$PWD\)', '{cwd_basename}'),
    (r'\(date\s+["\'][^"\']*["\']\)', '{time}'),
    (r'\(date\)', '{time}'),
]


def strip_ansi(text: str) -> str:
    """Remove ANSI escape codes (colors, formatting)."""
    ansi_pattern = re.compile(r'\x1b\[[0-9;]*m|\x1b\([AB]|\x1b\][^\x07]*\x07')
    return ansi_pattern.sub('', text)


def strip_bash_nonprinting(text: str) -> str:
    """Remove bash non-printing delimiters \\[ and \\]."""
    return re.sub(r'\\[\[\]]', '', text)


def strip_zsh_nonprinting(text: str) -> str:
    """Remove zsh non-printing delimiters %{ and %}."""
    return re.sub(r'%[{}]', '', text)


def strip_newlines(text: str) -> str:
    """Remove newline escapes, keeping only the last line."""
    text = re.sub(r'\\n', ' ', text)
    lines = text.split('\n')
    return lines[-1] if lines else text


def parse_bash_ps1(ps1: str) -> str:
    """Convert bash PS1 to Claude Code statusLine format."""
    result = ps1
    result = strip_ansi(result)
    result = strip_bash_nonprinting(result)
    result = strip_newlines(result)

    for escape, token in BASH_ESCAPES.items():
        result = result.replace(escape, token)

    # Clean up unsupported escapes
    result = re.sub(r'\\[a-zA-Z]', '', result)
    return result.strip()


def parse_zsh_prompt(prompt: str) -> str:
    """Convert zsh PROMPT to Claude Code statusLine format."""
    result = prompt
    result = strip_ansi(result)
    result = strip_zsh_nonprinting(result)
    result = strip_newlines(result)

    # Handle conditional expressions %(?..)
    result = re.sub(r'%\([^)]+\)', '', result)

    # Handle color codes %F{red}...%f
    result = re.sub(r'%[FKfkBS](\{[^}]+\})?', '', result)

    for escape, token in ZSH_ESCAPES.items():
        result = result.replace(escape, token)

    # Clean up unsupported escapes
    result = re.sub(r'%[a-zA-Z]', '', result)
    return result.strip()


def parse_fish_prompt(content: str) -> str:
    """
    Convert fish fish_prompt function to Claude Code statusLine format.

    Fish prompts are functions, so we analyze the echo/printf statements
    and reconstruct a simplified version.
    """
    # Extract the function body
    match = re.search(r'function\s+fish_prompt.*?end', content, re.DOTALL | re.IGNORECASE)
    if match:
        content = match.group(0)

    # Remove comments
    content = re.sub(r'#.*$', '', content, flags=re.MULTILINE)

    # Remove set_color commands
    content = re.sub(r'set_color\s+\S+', '', content)

    # Find echo/printf statements and extract their arguments
    output_parts = []

    # Look for echo statements
    for match in re.finditer(r'echo\s+-n\s+(.+?)(?:\n|$)', content):
        output_parts.append(match.group(1))
    for match in re.finditer(r'echo\s+(.+?)(?:\n|$)', content):
        if '-n' not in match.group(0):
            output_parts.append(match.group(1))

    # Look for printf statements
    for match in re.finditer(r'printf\s+["\']([^"\']+)["\']([^"\'\n]*)', content):
        fmt = match.group(1)
        args = match.group(2).strip()
        # Simple format string handling
        if '%s' in fmt and args:
            output_parts.append(args)
        else:
            output_parts.append(fmt)

    # Join all output parts
    combined = ' '.join(output_parts)

    # Strip quotes
    combined = re.sub(r'["\']', '', combined)

    # Apply fish patterns
    for pattern, token in FISH_PATTERNS:
        combined = re.sub(pattern, token, combined)

    # Clean up fish syntax artifacts
    combined = re.sub(r'\s+', ' ', combined)
    combined = re.sub(r'[()]', '', combined)

    # If we couldn't parse anything useful, return a sensible default
    if not any(token in combined for token in ['{user}', '{hostname}', '{cwd}']):
        # Check if any recognizable elements exist in original content
        has_user = bool(re.search(r'\$USER|whoami', content))
        has_host = bool(re.search(r'\$hostname|hostname', content, re.IGNORECASE))
        has_pwd = bool(re.search(r'\$PWD|pwd|prompt_pwd', content))

        parts = []
        if has_user:
            parts.append('{user}')
        if has_host:
            parts.append('@{hostname}')
        if has_pwd:
            parts.append(':{cwd}')
        parts.append('$ ')

        return ''.join(parts) if parts else '{user}@{hostname}:{cwd}$ '

    return combined.strip() + ' '


def extract_ps1_from_file(filepath: Path) -> Optional[str]:
    """Extract PS1/PROMPT from a shell config file."""
    if not filepath.exists():
        return None

    content = filepath.read_text(errors='ignore')

    patterns = [
        r"PS1=['\"]([^'\"]+)['\"]",
        r'PS1=([^\n]+)',
        r"PROMPT=['\"]([^'\"]+)['\"]",
        r'PROMPT=([^\n]+)',
        r"export PS1=['\"]([^'\"]+)['\"]",
        r"export PROMPT=['\"]([^'\"]+)['\"]",
    ]

    for pattern in patterns:
        match = re.search(pattern, content)
        if match:
            return match.group(1)

    return None


def extract_fish_prompt(filepath: Path) -> Optional[str]:
    """Extract fish_prompt function from fish config."""
    if not filepath.exists():
        return None

    content = filepath.read_text(errors='ignore')

    if 'fish_prompt' in content or 'echo' in content or 'printf' in content:
        return content

    return None


def extract_powershell_prompt(filepath: Path) -> Optional[str]:
    """Extract prompt function from PowerShell profile."""
    if not filepath.exists():
        return None

    content = filepath.read_text(errors='ignore')

    match = re.search(r'function\s+prompt\s*\{([^}]+)\}', content, re.IGNORECASE | re.DOTALL)
    if match:
        body = match.group(1)

        # Build statusline from detected elements
        parts = []

        if re.search(r'\$env:USERNAME|\$env:USER', body, re.IGNORECASE):
            parts.append('{user}')
        if re.search(r'\$env:COMPUTERNAME|hostname', body, re.IGNORECASE):
            if parts:
                parts.append('@')
            parts.append('{hostname}')
        if re.search(r'Get-Location|\$PWD|\$pwd', body, re.IGNORECASE):
            if parts:
                parts.append(':')
            parts.append('{cwd}')

        if parts:
            parts.append('> ')
            return ''.join(parts)

        # Fallback: extract string literals
        string_match = re.search(r'["\']([^"\']+)["\']', body)
        if string_match:
            return string_match.group(1)

    return None


def detect_shell_config() -> tuple[Optional[str], str, Path]:
    """
    Auto-detect shell configuration.
    Returns: (prompt_content, shell_type, config_path)
    """
    home = Path.home()

    configs = [
        # Fish (check first as it's most specific)
        (home / '.config' / 'fish' / 'functions' / 'fish_prompt.fish', 'fish'),
        (home / '.config' / 'fish' / 'config.fish', 'fish'),
        # Zsh
        (home / '.zshrc', 'zsh'),
        (home / '.zprofile', 'zsh'),
        # Bash
        (home / '.bashrc', 'bash'),
        (home / '.bash_profile', 'bash'),
        (home / '.profile', 'bash'),
    ]

    # Windows-specific
    if sys.platform == 'win32':
        userprofile = Path(os.environ.get('USERPROFILE', ''))

        # PowerShell profiles
        ps_profile = userprofile / 'Documents' / 'PowerShell' / 'Microsoft.PowerShell_profile.ps1'
        wps_profile = userprofile / 'Documents' / 'WindowsPowerShell' / 'Microsoft.PowerShell_profile.ps1'

        configs = [
            (ps_profile, 'powershell'),
            (wps_profile, 'powershell'),
            (userprofile / '.bashrc', 'bash'),  # Git Bash
        ] + configs

    for config_path, shell_type in configs:
        if not config_path.exists():
            continue

        if shell_type == 'fish':
            prompt = extract_fish_prompt(config_path)
        elif shell_type == 'powershell':
            prompt = extract_powershell_prompt(config_path)
        else:
            prompt = extract_ps1_from_file(config_path)

        if prompt:
            return prompt, shell_type, config_path

    return None, 'unknown', Path('')


def convert_prompt(prompt: str, shell_type: str) -> str:
    """Convert a prompt string based on shell type."""
    if shell_type == 'zsh':
        return parse_zsh_prompt(prompt)
    elif shell_type == 'fish':
        return parse_fish_prompt(prompt)
    elif shell_type == 'powershell':
        return prompt  # Already converted during extraction
    else:
        return parse_bash_ps1(prompt)


def get_preview_values() -> dict:
    """Get current system values for preview."""
    import getpass
    import socket
    from datetime import datetime

    return {
        '{user}': getpass.getuser(),
        '{hostname}': socket.gethostname().split('.')[0],
        '{cwd}': os.getcwd(),
        '{cwd_basename}': os.path.basename(os.getcwd()) or '/',
        '{time}': datetime.now().strftime('%H:%M'),
        '{time_12}': datetime.now().strftime('%I:%M %p'),
        '{date}': datetime.now().strftime('%Y-%m-%d'),
        '{jobs}': '0',
        '{history_num}': '1',
        '{command_num}': '1',
    }


def preview_statusline(statusline: str) -> str:
    """Replace tokens with actual values for preview."""
    result = statusline
    for token, value in get_preview_values().items():
        result = result.replace(token, value)
    return result


def get_claude_settings_path() -> Path:
    """Get path to Claude Code local settings."""
    return Path.cwd() / '.claude' / 'settings.local.json'


def apply_statusline(statusline: str, confirm: bool = False) -> bool:
    """Apply statusLine to Claude Code settings."""
    settings_path = get_claude_settings_path()

    if settings_path.exists():
        settings = json.loads(settings_path.read_text())
    else:
        settings = {}
        settings_path.parent.mkdir(parents=True, exist_ok=True)

    old_value = settings.get('statusLine', '(not set)')
    settings['statusLine'] = statusline

    if not confirm:
        print(f"Would update {settings_path}")
        print(f"  Old: {old_value}")
        print(f"  New: {statusline}")
        print(f"\nPreview: {preview_statusline(statusline)}")
        print("\nRun with --confirm to apply.")
        return False

    settings_path.write_text(json.dumps(settings, indent=2))
    print(f"Updated {settings_path}")
    print(f"  statusLine: {statusline}")
    print(f"  Preview: {preview_statusline(statusline)}")
    return True


def main():
    parser = argparse.ArgumentParser(
        prog='shim',
        description='Shimmer: Reflect your shell prompt into Claude Code statusLine',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  shim parse "\\u@\\h:\\w\\$ "
  shim parse --zsh "%%n@%%m:%%~%%# "
  shim detect
  shim detect --file ~/.config/fish/functions/fish_prompt.fish
  shim preview "\\u@\\h:\\w"
  shim apply --confirm
        """
    )

    subparsers = parser.add_subparsers(dest='command', required=True)

    # Parse command
    parse_p = subparsers.add_parser('parse', help='Parse a prompt string')
    parse_p.add_argument('prompt', help='The prompt string to parse')
    shell_group = parse_p.add_mutually_exclusive_group()
    shell_group.add_argument('--bash', action='store_true', help='Parse as bash PS1 (default)')
    shell_group.add_argument('--zsh', action='store_true', help='Parse as zsh PROMPT')
    shell_group.add_argument('--fish', action='store_true', help='Parse as fish prompt')

    # Detect command
    detect_p = subparsers.add_parser('detect', help='Auto-detect shell config')
    detect_p.add_argument('--file', type=Path, help='Specific config file to read')
    detect_p.add_argument('--shell', choices=['bash', 'zsh', 'fish', 'powershell'],
                          help='Shell type (auto-detected if not specified)')

    # Preview command
    preview_p = subparsers.add_parser('preview', help='Preview statusLine with real values')
    preview_p.add_argument('prompt', nargs='?', help='Prompt to preview (or use detected)')
    preview_p.add_argument('--zsh', action='store_true', help='Parse as zsh prompt')
    preview_p.add_argument('--fish', action='store_true', help='Parse as fish prompt')

    # Apply command
    apply_p = subparsers.add_parser('apply', help='Apply to Claude Code settings')
    apply_p.add_argument('--statusline', help='StatusLine to apply (or use detected)')
    apply_p.add_argument('--preview', action='store_true', help='Preview changes without applying')
    apply_p.add_argument('--confirm', action='store_true', help='Actually apply changes')

    args = parser.parse_args()

    if args.command == 'parse':
        if args.zsh:
            result = parse_zsh_prompt(args.prompt)
        elif args.fish:
            result = parse_fish_prompt(args.prompt)
        else:
            result = parse_bash_ps1(args.prompt)
        print(result)

    elif args.command == 'detect':
        if args.file:
            shell_type = args.shell
            if not shell_type:
                name = args.file.name.lower()
                parts = str(args.file).lower()
                if 'fish' in parts:
                    shell_type = 'fish'
                elif 'zsh' in name:
                    shell_type = 'zsh'
                elif name.endswith('.ps1') or 'powershell' in parts:
                    shell_type = 'powershell'
                else:
                    shell_type = 'bash'

            if shell_type == 'fish':
                prompt = extract_fish_prompt(args.file)
            elif shell_type == 'powershell':
                prompt = extract_powershell_prompt(args.file)
            else:
                prompt = extract_ps1_from_file(args.file)

            if prompt:
                print(f"Found in {args.file} ({shell_type}):")
                converted = convert_prompt(prompt, shell_type)
                print(f"  StatusLine: {converted}")
                print(f"  Preview: {preview_statusline(converted)}")
            else:
                print(f"No prompt found in {args.file}")
                sys.exit(1)
        else:
            prompt, shell_type, config_path = detect_shell_config()
            if prompt:
                print(f"Detected {shell_type} config: {config_path}")
                converted = convert_prompt(prompt, shell_type)
                print(f"  StatusLine: {converted}")
                print(f"  Preview: {preview_statusline(converted)}")
            else:
                print("No shell configuration detected.")
                print("\nSearched locations:")
                print("  - ~/.config/fish/functions/fish_prompt.fish")
                print("  - ~/.config/fish/config.fish")
                print("  - ~/.zshrc, ~/.zprofile")
                print("  - ~/.bashrc, ~/.bash_profile, ~/.profile")
                if sys.platform == 'win32':
                    print("  - PowerShell profiles")
                    print("  - Git Bash .bashrc")
                sys.exit(1)

    elif args.command == 'preview':
        if args.prompt:
            if args.zsh:
                statusline = parse_zsh_prompt(args.prompt)
            elif args.fish:
                statusline = parse_fish_prompt(args.prompt)
            else:
                statusline = parse_bash_ps1(args.prompt)
        else:
            prompt, shell_type, _ = detect_shell_config()
            if prompt:
                statusline = convert_prompt(prompt, shell_type)
            else:
                statusline = '{user}@{hostname}:{cwd}$ '

        print(f"StatusLine: {statusline}")
        print(f"Preview:    {preview_statusline(statusline)}")

    elif args.command == 'apply':
        if args.statusline:
            statusline = args.statusline
        else:
            prompt, shell_type, _ = detect_shell_config()
            if prompt:
                statusline = convert_prompt(prompt, shell_type)
            else:
                print("No prompt detected. Use --statusline to specify one.")
                sys.exit(1)

        if args.preview or not args.confirm:
            apply_statusline(statusline, confirm=False)
        else:
            apply_statusline(statusline, confirm=True)


if __name__ == '__main__':
    main()
