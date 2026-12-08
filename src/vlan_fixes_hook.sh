#!/bin/sh
# DEI selected-service repair. Called/sourced by 8311-vlansd in hook-only mode.
# No installation-specific switch_cli writes and no legacy lctfix helper.
(
    exec 3>&- 4>&- 5>&- 6>&- 7>&- 8>&- 9>&-
    . "${DEI_PON_CONF_DIR:-${DEI835_CONF_DIR:-/ptconf/8311}}/dei-pon-lib.sh" || exit 1
    dei_select_config_path
    if [ -z "${dei_config_path}" ] || [ ! -f "${dei_config_path}" ] || [ ! -r "${dei_config_path}" ]; then
        echo 'Firmware hook: selected TOML is missing or unreadable.' >&2
        exit 1
    fi
    [ ! -L "${DEI_RUN}" ] && mkdir -p "${DEI_RUN}" || exit 1
    for lock in "${DEI_RUN}/event.lock" "${DEI_RUN}/worker.lock"; do
        [ ! -L "${lock}" ] && { [ ! -e "${lock}" ] || [ -f "${lock}" ]; } || exit 1
    done
    # At most one launcher can wait behind an active repair or one-shot.
    # Further firmware events are covered by that launcher's fresh discovery.
    exec 6>>"${DEI_RUN}/event.lock"
    flock -n 6 || exit 0
    exec 9>>"${DEI_RUN}/worker.lock"
    rm -f "${DEI_RUN}/stop" || exit 1
    (
        if ! flock -n 9; then
            # Publish the actual launcher PID, not the parent shell's $$.
            # The sleeping worker checks the launcher's open lock descriptors.
            IFS=' ' read -r launcher_pid _ </proc/self/stat || exit 1
            printf '%s\n' "${launcher_pid}" >"${DEI_RUN}/event.lock" || exit 1
            flock 9 || exit 1
            : >"${DEI_RUN}/event.lock"
        fi
        exec 6>&-
        [ ! -e "${DEI_RUN}/stop" ] || exit 0
        # Load the installed worker only after acquiring its lock: an upgrade
        # may have replaced the payload while this event was waiting.
        DEI_PON_CONFIG_PATH="${dei_config_path}" sh "${DEI_DIR}/keyring.sh" --watch
    ) </dev/null >/dev/null 2>&1 &
)
exit $?
