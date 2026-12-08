#!/bin/sh
# DEI selected-service repair. Firmware events interrupt slow monitoring.
# Optional management-port recovery runs only in the watcher, after explicit opt-in.
DEI_DIR=${DEI_PON_CONF_DIR:-${DEI835_CONF_DIR:-/ptconf/8311}}
. "${DEI_DIR}/dei-pon-lib.sh" || exit 1
case "${1:---watch}" in
    --check | --once | --watch) DEI_MODE=${1:---watch} ;;
    *)
        echo "Usage: keyring.sh [--check|--once|--watch]" >&2
        exit 2
        ;;
esac

# A check also prints the read-only management-port summary. One-shot repair
# leaves that port to the watcher, which alone can observe a stable sample.
dei_report_inspection() {
    dei_report_discovery
    [ "${DEI_MODE}" != --check ] || dei_report_management
}

if [ "${DEI_MODE}" != --watch ]; then
    dei_discover || {
        dei_report_inspection
        exit 1
    }
    DEI_FIRST=${DEI_SIGNATURE}
    sleep "${DEI_PON_SETTLE_SECONDS:-${DEI835_SETTLE_SECONDS:-1}}"
    dei_discover || {
        dei_report_inspection
        exit 1
    }
    [ "${DEI_FIRST}" = "${DEI_SIGNATURE}" ] || {
        DEI_DISCOVERY_VALID=0
        DEI_ERROR="Provisioning changed; retry after it settles"
        dei_report_inspection
        exit 1
    }
    if [ "${DEI_MODE}" = --check ]; then
        dei_report_inspection
        exit 0
    fi
    mkdir -p "${DEI_RUN}" || exit 1
    exec 9>"${DEI_RUN}/worker.lock"
    flock -n 9 || {
        dei_report_discovery
        echo "Repair lock is busy; an enabled monitor checks again on its schedule or a firmware event"
        exit 0
    }
    DEI_LOGGING=1
    dei_report_discovery
    dei_flush_log || exit 1
    dei_apply
    DEI_RESULT=$?
    dei_flush_log || exit 1
    exit "${DEI_RESULT}"
fi

mkdir -p "${DEI_RUN}" || exit 1
if [ ! /proc/self/fd/9 -ef "${DEI_RUN}/worker.lock" ]; then
    exec 9>>"${DEI_RUN}/worker.lock"
fi
flock -n 9 || exit 0
[ ! -e "${DEI_RUN}/stop" ] || exit 0
printf '%s\n' "$$" >"${DEI_RUN}/worker.pid"
trap 'rm -f "${DEI_RUN}/worker.pid"' EXIT
trap 'exit 0' TERM INT HUP
DEI_LOGGING=1
dei_log "Firmware event: waiting for stable service provisioning"
dei_flush_log || exit 1
DEI_PREVIOUS=
DEI_LAST_REPORT=
DEI_LAST_DISCOVERY=
DEI_LAST_BLOCKED_DISCOVERY=
DEI_PASSES=0
dei_max_passes=${DEI_PON_MAX_PASSES:-${DEI835_MAX_PASSES:-0}}
dei_slept=0
dei_phase=active
dei_recent_outage=0
dei_backoff=0
dei_management_left=600

# Only yield to a live firmware launcher waiting on this worker. An empty
# lock or a PID left behind by a dead launcher cannot strand outage recovery.
dei_event_waiting() {
    [ -s "${DEI_RUN}/event.lock" ] && IFS= read -r dei_launcher <"${DEI_RUN}/event.lock" || return 1
    case "${dei_launcher}" in
        '' | *[!0-9]*) return 1 ;;
        *) [ "/proc/${dei_launcher}/fd/6" -ef "${DEI_RUN}/event.lock" ] &&
            [ "/proc/${dei_launcher}/fd/9" -ef "${DEI_RUN}/worker.lock" ] ;;
    esac
}

while :; do
    DEI_APPLY_INVALIDATED=0
    DEI_SERVICE_SETTLED=0
    DEI_WAITING_FOR_SERVICE=0
    [ ! -e "${DEI_RUN}/stop" ] || {
        dei_log "Watcher stopped on request"
        break
    }
    if dei_runtime_config; then
        [ "${DEI_WATCH_ENABLED}" = true ] || {
            dei_log "Watcher disabled by configuration"
            break
        }
        DEI_CONFIG_READY=1
    else
        DEI_CONFIG_READY=0
    fi
    DEI_FIX_MODE=$(fw_printenv -n 8311_fix_vlans 2>/dev/null) || DEI_FIX_MODE=
    case "${DEI_FIX_MODE}" in
        0 | 1)
            dei_log "Fix VLANs mode changed to ${DEI_FIX_MODE}; watcher stopped"
            break
            ;;
        2) ;;
        *) DEI_ERROR="Cannot confirm hook-only mode; waiting without changes" ;;
    esac
    dei_manage=0
    if [ "${DEI_CONFIG_READY}" = 1 ] && [ "${DEI_FIX_MODE}" = 2 ] &&
        [ "${DEI_LCT_ENABLED}" = true ] && [ "${dei_management_left}" -gt 0 ]; then
        dei_manage=1
    fi
    if [ "${DEI_CONFIG_READY}" = 1 ] && [ "${DEI_FIX_MODE}" = 2 ] && dei_discover event; then
        if [ "${dei_recent_outage}" = 1 ]; then dei_slept=0; fi
        if [ "${DEI_SIGNATURE}" = "${DEI_PREVIOUS}" ]; then
            if [ "${DEI_SIGNATURE}" != "${DEI_LAST_DISCOVERY}" ]; then
                dei_report_discovery
                DEI_LAST_DISCOVERY=${DEI_SIGNATURE}
            fi
            dei_flush_log || exit 1
            DEI_LAST_BLOCKED_DISCOVERY=
            if [ "${dei_manage}" = 0 ] && dei_event_matches_target; then
                DEI_SERVICE_SETTLED=1
            elif [ "${dei_phase}" = healthy ]; then
                # The preceding sample may be ten minutes old. This audit is
                # the first of two fresh observations required before repair.
                DEI_REPORT="Service settings changed; waiting for fresh confirmation"
            elif dei_apply; then
                DEI_SERVICE_SETTLED=1
            else
                DEI_REPORT="Repair incomplete; will retry"
            fi
            if [ "${DEI_SERVICE_SETTLED}" = 1 ]; then
                DEI_REPORT="Healthy VLAN ${DEI_VLAN}: ${DEI_MAPPER} GEMs=${DEI_GEMS}"
            fi
        else
            DEI_REPORT="Waiting for stable VLAN ${DEI_VLAN}: ${DEI_MAPPER} GEMs=${DEI_GEMS}"
        fi
        if [ "${DEI_APPLY_INVALIDATED}" = 1 ]; then
            DEI_PREVIOUS=
            DEI_LAST_DISCOVERY=
        else
            DEI_PREVIOUS=${DEI_SIGNATURE}
        fi
    else
        DEI_PREVIOUS=
        DEI_LAST_DISCOVERY=
        if [ "${DEI_CONFIG_READY}" != 1 ] || [ "${DEI_FIX_MODE}" != 2 ]; then
            DEI_MAPPER_CONFIRMED=0
            DEI_DISCOVERY_VALID=0
            DEI_MAPPER=
            DEI_GEMS=
            DEI_GEM_DETAILS=
        fi
        DEI_REPORT=${DEI_ERROR}
        DEI_BLOCKED_DISCOVERY="${DEI_ERROR}|${DEI_MAPPER:-}|${DEI_GEMS:-}|${DEI_GEM_DETAILS:-}"
        if [ "${DEI_BLOCKED_DISCOVERY}" != "${DEI_LAST_BLOCKED_DISCOVERY}" ]; then
            dei_report_discovery
            DEI_LAST_BLOCKED_DISCOVERY=${DEI_BLOCKED_DISCOVERY}
        fi
    fi
    if [ "${DEI_REPORT}" != "${DEI_LAST_REPORT}" ]; then
        dei_log "${DEI_REPORT}"
        DEI_LAST_REPORT=${DEI_REPORT}
    fi
    # Management recovery follows the selected service's own repair and needs
    # the same confirmed hook-only mode. It never widens what that repair may
    # change, and a cleared opt-in discards every pending sample.
    DEI_LCT_STATE=
    # Service revalidation can reload the TOML during this pass.
    if [ "${DEI_LCT_ENABLED}" != true ]; then dei_manage=0; fi
    if [ "${dei_manage}" = 1 ]; then
        if dei_lct_load; then
            dei_lct_watch "${DEI_SERVICE_SETTLED}"
        elif [ "${DEI_LCT_MISSING:-0}" != 1 ]; then
            DEI_LCT_MISSING=1
            dei_log 'Management port: the recovery helper is missing or unreadable; no changes'
        fi
    elif [ "${DEI_LCT_LOADED:-0}" = 1 ]; then
        dei_lct_forget
    fi
    DEI_PASSES=$((DEI_PASSES + 1))
    # Offline simulations can stop after a known number of observations.
    if [ "${dei_max_passes}" -gt 0 ] && [ "${DEI_PASSES}" -ge "${dei_max_passes}" ]; then break; fi
    dei_recent_outage=${DEI_WAITING_FOR_SERVICE}
    if [ "${dei_phase}" = healthy ] || { [ "${dei_phase}" = outage ] && [ "${DEI_WAITING_FOR_SERVICE}" = 0 ]; }; then
        dei_slept=0
        dei_backoff=0
    fi
    dei_remaining=$((60 - dei_slept))
    # Never shorten the interval counted by the optional management helper.
    if [ "${dei_manage}" = 1 ]; then
        if [ "${dei_management_left}" -lt "${DEI_INTERVAL}" ]; then
            dei_management_left=0
            dei_manage=0
        elif [ "${dei_management_left}" -gt "${dei_remaining}" ]; then
            dei_remaining=${dei_management_left}
        fi
    fi
    if [ "${DEI_SERVICE_SETTLED}" = 1 ] && { [ "${dei_manage}" = 0 ] || [ "${DEI_LCT_STATE}" = healthy ]; }; then
        if [ "${dei_phase}" != healthy ]; then dei_log "Service verified; next healthy check in ${DEI_HEALTHY_INTERVAL}s"; fi
        dei_phase=healthy
        dei_wait=${DEI_HEALTHY_INTERVAL}
        dei_management_left=0
    elif [ "${dei_remaining}" -gt 0 ]; then
        dei_phase=active
        dei_wait=${DEI_INTERVAL}
        if [ "${dei_wait}" -gt "${dei_remaining}" ]; then dei_wait=${dei_remaining}; fi
    elif [ "${DEI_WAITING_FOR_SERVICE}" = 1 ]; then
        dei_previous_delay=${dei_backoff}
        if [ "${dei_backoff}" -lt "${DEI_INTERVAL}" ]; then dei_backoff=${DEI_INTERVAL}; fi
        dei_backoff=$((dei_backoff * 2))
        if [ "${dei_backoff}" -gt 300 ]; then dei_backoff=300; fi
        if [ "${dei_phase}" != outage ] || [ "${dei_previous_delay}" != "${dei_backoff}" ]; then
            dei_log "Service unavailable; next probe in ${dei_backoff}s"
        fi
        dei_phase=outage
        dei_wait=${dei_backoff}
    else
        dei_log "Provisioning observation window ended; waiting for another firmware event"
        break
    fi
    dei_flush_log || exit 1
    # Long configured intervals must still let an installer stop us promptly.
    while [ "${dei_wait}" -gt 0 ] && [ ! -e "${DEI_RUN}/stop" ]; do
        if [ "${dei_phase}" != active ] && dei_event_waiting; then break 2; fi
        dei_chunk=${dei_wait}
        if [ "${dei_chunk}" -gt 10 ]; then dei_chunk=10; fi
        sleep "${dei_chunk}" || exit 1
        dei_wait=$((dei_wait - dei_chunk))
        if [ "${dei_phase}" = active ]; then dei_slept=$((dei_slept + dei_chunk)); fi
        if [ "${dei_management_left}" -gt 0 ]; then dei_management_left=$((dei_management_left - dei_chunk)); fi
    done
done
dei_flush_log
