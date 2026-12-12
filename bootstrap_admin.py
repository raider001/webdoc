"""Offline, explicit first-administrator creation. Never exposed over HTTP."""
import argparse
import getpass
import os
from serve import load_config
import webdoc_auth
import webdoc_mail


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', default=os.environ.get('WEBDOC_CONFIG'),
                        help='Path to config.json (or set WEBDOC_CONFIG)')
    parser.add_argument('--username', required=True)
    parser.add_argument('--email', default='', help='Admin email (required for email_otp loginMode)')
    parser.add_argument('--passwordless', action='store_true',
                        help='Create account without a password (for email_otp loginMode)')
    args = parser.parse_args()
    if not args.config:
        parser.error('--config is required (or set WEBDOC_CONFIG)')
    cfg = load_config(args.config)['auth']
    store = webdoc_auth.UserStore(cfg.users_file, cfg.pbkdf2_iterations, secret_key=cfg.secret_key())
    if any(u['admin'] or cfg.is_admin_groups(u['groups']) for u in store.list_users()):
        parser.error('an administrator already exists')

    email = args.email.strip()
    if cfg.login_mode == 'email_otp' or args.passwordless:
        if not email:
            email = input('New administrator email: ').strip()
        ok, message = webdoc_mail.validate_email(email)
        if not ok:
            parser.error(message)

    password = None
    if not args.passwordless and cfg.login_mode != 'email_otp':
        password = getpass.getpass('New administrator password: ')
        ok, message = webdoc_auth.validate_password(password, cfg.password_min_length)
        if not ok:
            parser.error(message)
        if password != getpass.getpass('Confirm password: '):
            parser.error('passwords differ')

    _, error = store.create(args.username, password, admin=True, email=email or None)
    if error:
        parser.error(error)
    print('Administrator created.')


if __name__ == '__main__':
    main()
