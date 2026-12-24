# Changelog

Notes for earlier versions are on the [releases page](https://github.com/JoshuaMGoth/centienc/releases).

## [1.10.5] - 2026-12-24

### Security
- The sudo password saved for a monitored server is no longer placed in the command CentienC runs on that server.
  It was visible in the process list to any local user there while nginx, Apache or Fail2Ban checks were running.
  It is now sent over the encrypted SSH channel's standard input.

  Only servers with a saved sudo password were affected. **After upgrading, change the sudo password on those servers
  and update it in CentienC.** Change it after the upgrade, not before, or the new password is exposed too.

### Changed
- The package version in `pyproject.toml` now matches the application version.

### Added
- Tests for running commands with sudo.
