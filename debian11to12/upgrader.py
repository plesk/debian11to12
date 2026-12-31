# Copyright 2023-2024. WebPros International GmbH. All rights reserved.

import argparse
import os
import typing

from pleskdistup import actions
from pleskdistup.common import action, feedback, strings
from pleskdistup.phase import Phase
from pleskdistup.upgrader import dist, DistUpgrader, DistUpgraderFactory, PathType

import debian11to12.config


class Debian11to12Upgrader(DistUpgrader):
    _distro_from = dist.Debian("11")
    _distro_to = dist.Debian("12")

    def __init__(self):
        super().__init__()

        self.downgrade_allowed = False
        self.remove_wireguard_dkms = False

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(From {self._distro_from}, To {self._distro_to})"

    def __str__(self) -> str:
        return f"{self.__class__.__name__}"

    @classmethod
    def supports(
        cls,
        from_system: typing.Optional[dist.Distro] = None,
        to_system: typing.Optional[dist.Distro] = None
    ) -> bool:
        return (
            (from_system is None or cls._distro_from == from_system)
            and (to_system is None or cls._distro_to == to_system)
        )

    @property
    def upgrader_name(self) -> str:
        return "Plesk::Debian11to12Upgrader"

    @property
    def upgrader_version(self) -> str:
        return debian11to12.config.revision

    @property
    def issues_url(self) -> str:
        return "https://github.com/plesk/debian11to12/issues"

    def prepare_feedback(
        self,
        feed: feedback.Feedback,
    ) -> feedback.Feedback:
        feed.collect_actions += [
            feedback.collect_installed_packages_apt,
            feedback.collect_installed_packages_dpkg,
            feedback.collect_apt_policy,
            feedback.collect_plesk_version,
            feedback.collect_kernel_modules,
        ]
        return feed

    def construct_actions(
        self,
        upgrader_bin_path: PathType,
        options: typing.Any,
        phase: Phase
    ) -> typing.Dict[str, typing.List[action.ActiveAction]]:
        new_os = str(self._distro_to)
        distupgrade_packages_path = os.path.join(options.state_dir, "dist-upgrader-distupgrade-extra-packages.list")
        return {
            "Prepare": [
                actions.HandleConversionStatus(options.status_flag_path, options.completion_flag_path),
                # Added even when the flag is disabled, because --revert does not get the flags of the conversion
                actions.RemoveReplacePackages(
                    {"wireguard-dkms": ""},
                    os.path.join(options.state_dir, "dist-upgrader-wireguard-dkms.list"),
                    "remove wireguard-dkms",
                ),
                actions.AddFinishSshLoginMessage(new_os),  # Executed at the finish phase only
                actions.AddInProgressSshLoginMessage(new_os),
                actions.AddUpgradeSystemdService(os.path.abspath(upgrader_bin_path), options),
                actions.DisablePleskSshBanner(),
                actions.RepairPleskInstallation(),  # Executed at the finish phase only
                actions.UpgradePackages(allow_downgrade=self.downgrade_allowed),
                actions.UpdatePlesk(),
                actions.ConfigureMariadb({
                    "mysqld.bind-address": {
                        "prepare": actions.ConfigValueReplacer(new_value="127.0.0.1", old_value="::ffff:127.0.0.1"),
                        "revert": actions.ConfigValueReplacer(new_value="::ffff:127.0.0.1", old_value="127.0.0.1"),
                    },
                    "mysqld.innodb_fast_shutdown": {
                        "prepare": actions.ConfigValueReplacer(new_value="0", old_value=None),
                        "revert": actions.ConfigValueReplacer(new_value=None, old_value="0"),
                    },
                }),
                actions.AddSystemdResolvedToDistupgradePackages(distupgrade_packages_path),
            ],
            "Switch repositories": [
                actions.AdoptAptRepositoriesUbuntu([
                    strings.create_replace_string_function('bullseye', 'bookworm'),
                    strings.create_replace_regexp_function(r'(http|https)://([^/]+)/(\b.*)(debian|debian-testing)/11\.11(\b.*)', '\g<1>://\g<2>/\g<3>\g<4>/12.7\g<5>'),
                    strings.create_replace_regexp_function(r'(http|https)://([^/]+)/(\b.*)(debian|debian-testing)/11(\b.*)', '\g<1>://\g<2>/\g<3>\g<4>/12\g<5>'),
                    strings.create_replace_regexp_function(r'://archive\.debian\.org/(\S*\s+bookworm)', r'://deb.debian.org/\g<1>'),
                    ], name="modify apt repositories to new OS"
                ),
                actions.SwitchPleskRepositories(to_os_version="12"),
            ],
            "Pre-install packages": [
                actions.InstallPackages([
                    "base-files", "linux-image-amd64", "libc6", "python3", "mariadb-server"
                ]),
            ],
            "Reboot": [
                actions.Reboot(),
            ],
            "Update Plesk": [
                actions.UpdatePlesk(update_cmd_args=["--skip-cleanup"]),
            ],
            "Update Plesk extensions": [
                actions.UpdatePleskExtensions(["panel-migrator", "site-import", "docker", "grafana", "ruby"]),
            ],
            "Dist-upgrade": [
                actions.DoDistupgrade(distupgrade_packages_path),
            ],
            "Finishing actions": [
                actions.Reboot(prepare_next_phase=Phase.FINISH, name="reboot and perform finishing actions"),
                actions.Reboot(prepare_reboot=None, post_reboot=action.RebootType.AFTER_LAST_STAGE, name="final reboot"),
            ],
        }

    def get_check_actions(self, options: typing.Any, phase: Phase) -> typing.List[action.CheckAction]:
        if phase is Phase.FINISH:
            return []

        checks = [
            actions.AssertMinPleskVersion("18.0.57"),
            actions.AssertPleskInstallerNotInProgress(),
            actions.AssertMinPhpVersion("7.4"),
            actions.AssertDpkgNotLocked(),
            actions.AssertNotInContainer(),
            actions.AssertGrubInstallDeviceExists(),
            actions.AssertAptUpgradePackagesDownloadable(
                allow_downgrade=self.downgrade_allowed,
                skip_if_repository_enabled="archive.debian.org/debian-security",
                description_addition="""
\tIf the files are under 'debian-security', security support of Debian 11 has ended and the files are
\tavailable only from the Debian archive. Replace the 'bullseye-security' line in the apt sources with:
\t- deb http://archive.debian.org/debian-security bullseye-security main contrib non-free
\tthen run 'apt-get update' and start the dist-upgrade again. The dist-upgrade switches this line
\tto the Debian 12 repository by itself.
""",
            ),
        ]

        if not self.remove_wireguard_dkms:
            checks.append(actions.AssertPackageIsNotInstalled(
                "wireguard-dkms",
                description="""The 'wireguard-dkms' package is installed. The dkms of Debian 12 fails on this package when it configures
\ta new kernel, which breaks the dist-upgrade. The Debian 11 and Debian 12 kernels have WireGuard built in, so the package
\tis not needed unless the server runs a custom kernel older than 5.6.
\tTo proceed with the dist-upgrade, remove the package by calling:
\t- apt-get purge wireguard-dkms
\tor run the dist-upgrade with the --remove-wireguard-dkms option to remove it automatically.
""",
            ))

        return checks

    def parse_args(self, args: typing.Sequence[str]) -> None:
        DESC_MESSAGE = f"""Use this upgrader to dist-upgrade an {self._distro_from} server with Plesk to {self._distro_to}. The process consists of the following general stages:

-- Preparation (about 5 minutes) - The OS is prepared for the conversion.
-- Conversion (about 15 minutes) - Plesk and system dist-upgrade is performed.
-- Finalization (about 5 minutes) - The server is returned to normal operation.

The system will be rebooted after each of the stages, so reboot times
should be added to get the total time estimate.

To see the detailed plan, run the utility with the --show-plan option.

For assistance, submit an issue here {self.issues_url}
and attach the feedback archive generated with --prepare-feedback or at least the log file.
"""
        parser = argparse.ArgumentParser(
            usage=argparse.SUPPRESS,
            description=DESC_MESSAGE,
            formatter_class=argparse.RawDescriptionHelpFormatter,
            add_help=False,
        )
        parser.add_argument(
            "-h", "--help", action="help", default=argparse.SUPPRESS,
            help=argparse.SUPPRESS,
        )
        parser.add_argument("--allow-downgrade", action="store_true", dest="downgrade_allowed", default=False,
                            help="Allow packages downgrade. In some cases, apt may downgrade packages to the previous version during the dist-upgrade.")
        parser.add_argument("--remove-wireguard-dkms", action="store_true", dest="remove_wireguard_dkms", default=False,
                            help="Remove the wireguard-dkms package before the dist-upgrade. The Debian 12 kernel has WireGuard built in, "
                            "and the package makes the dkms of Debian 12 fail to configure new kernels during the dist-upgrade. "
                            "A revert of the dist-upgrade installs the package back.")
        options = parser.parse_args(args)

        self.downgrade_allowed = options.downgrade_allowed
        self.remove_wireguard_dkms = options.remove_wireguard_dkms


class Debian11to12Factory(DistUpgraderFactory):
    def __init__(self):
        super().__init__()

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(upgrader_name={self.upgrader_name})"

    def __str__(self) -> str:
        return f"{self.__class__.__name__} (creates {self.upgrader_name})"

    def supports(
        self,
        from_system: typing.Optional[dist.Distro] = None,
        to_system: typing.Optional[dist.Distro] = None
    ) -> bool:
        return Debian11to12Upgrader.supports(from_system, to_system)

    @property
    def upgrader_name(self) -> str:
        return "Plesk::Debian11to12Upgrader"

    def create_upgrader(self, *args, **kwargs) -> DistUpgrader:
        return Debian11to12Upgrader(*args, **kwargs)
