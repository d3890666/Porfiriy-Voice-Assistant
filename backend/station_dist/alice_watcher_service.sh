#!/bin/sh
set -eu
base="/data/opt/alice-watcher"
pidfile="$base/watcher.pid"
logfile="$base/watcher.log"

airplay_log="${STATION_AIRPLAY_LOG:-/data/opt/station-airplay/receiver.log}"

resolve_porfiriy_host() {
    h=$(cat /data/opt/porfiriy_host 2>/dev/null | tr -d ' \r\n' || echo "")
    case "$h" in
        ""|127.*|172.17.*|172.30.*)
            h=""
            [ -f /data/opt/squeezelite/squeezelite.env ] && h=$(grep '^SQUEEZELITE_SERVER=' /data/opt/squeezelite/squeezelite.env 2>/dev/null | head -n 1 | cut -d= -f2- | tr -d '"'\'' \r' | cut -d: -f1)
            ;;
    esac
    printf '%s' "$h"
}

resolve_porfiriy_port() {
    p=$(cat /data/opt/porfiriy_port 2>/dev/null | tr -d ' \r\n' || echo "")
    case "$p" in
        ""|*[!0-9]*) p="8000" ;;
    esac
    printf '%s' "$p"
}

http_post_json() {
    url="$1"
    body="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -s -m 2 -X POST "$url" -H "Content-Type: application/json" -d "$body" >/dev/null 2>&1 &
    elif [ -x /data/opt/porfiriy-stationd/python/bin/python3.11 ]; then
        /data/opt/porfiriy-stationd/lib64/ld-linux-aarch64.so.1 \
            --library-path /data/opt/porfiriy-stationd/lib64:/data/opt/porfiriy-stationd/python/lib \
            /data/opt/porfiriy-stationd/python/bin/python3.11 -c \
            'import sys,urllib.request; req=urllib.request.Request(sys.argv[1], data=sys.argv[2].encode(), headers={"Content-Type":"application/json"}, method="POST"); urllib.request.urlopen(req, timeout=2).read()' \
            "$url" "$body" >/dev/null 2>&1 &
    fi
}

get_station_ip() {
    ip=$(cat /data/opt/porfiriy_my_ip 2>/dev/null | tr -d ' \r\n' || echo "")
    if [ -z "$ip" ]; then
        ip=$(ip -4 addr show wlan0 2>/dev/null | awk '/inet /{print $2}' | cut -d/ -f1 | head -n 1 || echo "")
    fi
    if [ -z "$ip" ]; then
        ip=$(ip route get 1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}' || echo "")
    fi
    printf '%s' "$ip"
}

send_state() {
    st="$1"
    host=$(resolve_porfiriy_host)
    [ -z "$host" ] && return 0
    port=$(resolve_porfiriy_port)
    http_post_json "http://${host}:${port}/api/station/alice_state" "{\"state\": \"$st\"}"
}

send_airplay_state() {
    st="$1"
    host=$(resolve_porfiriy_host)
    [ -z "$host" ] && return 0
    port=$(resolve_porfiriy_port)
    my_ip=$(get_station_ip)
    http_post_json "http://${host}:${port}/api/station/airplay_state" "{\"state\": \"$st\", \"ip\": \"$my_ip\"}"
}

running() {
    test -s "$pidfile" || return 1
    pid=$(cat "$pidfile" 2>/dev/null) || return 1
    [ -n "$pid" ] || { rm -f "$pidfile"; return 1; }
    case "$pid" in *[!0-9]*) rm -f "$pidfile"; return 1 ;; esac
    test "$pid" -gt 1 || { rm -f "$pidfile"; return 1; }
    if [ -d "/proc/$pid" ]; then
        if grep -q "alice-watcher" "/proc/$pid/cmdline" 2>/dev/null || grep -q "sh" "/proc/$pid/cmdline" 2>/dev/null; then
            kill -0 "$pid" 2>/dev/null && return 0
        fi
    fi
    rm -f "$pidfile"
    return 1
}

duck_music() {
    if [ -f /data/opt/disable_ducking ] || [ -f /tmp/disable_ducking ]; then
        return 0
    fi
    amixer set 'Music' 25% >/dev/null 2>&1 || true
    echo "$(date '+%Y/%m/%d %H:%M:%S') [WATCHER] Ducked Music mixer to 25%" >> "$logfile"
}

unduck_music() {
    amixer set 'Music' 100% >/dev/null 2>&1 || true
    echo "$(date '+%Y/%m/%d %H:%M:%S') [WATCHER] Restored Music mixer to 100%" >> "$logfile"
}

run_watcher() {
    mkdir -p "$(dirname "$airplay_log")"
    touch "$airplay_log"
    echo "$(date '+%Y/%m/%d %H:%M:%S') [WATCHER] Alice state watcher started" >> "$logfile"
    in_dialog=0
    watchdog_pid=""

    # Гарантируем регистрацию и начальный уровень 100% для виртуального микшера Music
    aplay -D music_duck -f S16_LE -c 2 -r 48000 -d 1 /dev/zero >/dev/null 2>&1 || true
    unduck_music

    cancel_watchdog() {
        if [ -n "$watchdog_pid" ]; then
            kill "$watchdog_pid" 2>/dev/null || true
            watchdog_pid=""
        fi
    }

    start_watchdog() {
        cancel_watchdog
        (
            sleep 25
            echo "$(date '+%Y/%m/%d %H:%M:%S') [WATCHER] Safety watchdog (25s timeout) fired -> restoring music" >> "$logfile"
            amixer set 'Music' 100% >/dev/null 2>&1 || true
        ) &
        watchdog_pid=$!
    }

    # Фоновый сторож взаимного исключения: останавливает AirPlay ТОЛЬКО при новом старте Squeezelite (0 -> 1)
    # и не мешает AirPlay во время 6-секундного окна постановки Squeezelite на паузу.
    (
        sq_prev=0
        log_chk=0
        while true; do
            sleep 1
            log_chk=$((log_chk + 1))
            if [ "$log_chk" -ge 60 ]; then
                log_chk=0
                if [ -f /tmp/station-airplay.log ]; then
                    sz=$(wc -c < /tmp/station-airplay.log 2>/dev/null || echo 0)
                    case "$sz" in *[!0-9]*|"") sz=0 ;; esac
                    [ "$sz" -gt 1048576 ] && : > /tmp/station-airplay.log
                fi
                if [ -f /tmp/porfiriy-stationd.log ]; then
                    sz2=$(wc -c < /tmp/porfiriy-stationd.log 2>/dev/null || echo 0)
                    case "$sz2" in *[!0-9]*|"") sz2=0 ;; esac
                    [ "$sz2" -gt 2097152 ] && : > /tmp/porfiriy-stationd.log
                fi
            fi
            sq_now=0
            sq_pid=$(cat /data/opt/squeezelite/squeezelite.pid 2>/dev/null || true)
            if [ -n "$sq_pid" ] && [ -d "/proc/$sq_pid/fd" ]; then
                if ls -la "/proc/$sq_pid/fd" 2>/dev/null | grep -q 'pcmC0D0p'; then
                    sq_now=1
                fi
            fi
            if [ "$sq_prev" -eq 0 ] && [ "$sq_now" -eq 1 ]; then
                if ps | grep -v grep | grep -q 'station-pcm'; then
                    grace_ok=1
                    if [ -f /tmp/airplay_priority_ts ]; then
                        ap_ts=$(cat /tmp/airplay_priority_ts 2>/dev/null || echo 0)
                        now_ts=$(date +%s 2>/dev/null || echo 0)
                        case "$ap_ts" in *[!0-9]*|"") ap_ts=0 ;; esac
                        case "$now_ts" in *[!0-9]*|"") now_ts=0 ;; esac
                        [ $((now_ts - ap_ts)) -lt 6 ] && grace_ok=0
                    fi
                    if [ "$grace_ok" -eq 1 ]; then
                        echo "$(date '+%Y/%m/%d %H:%M:%S') [WATCHER] Squeezelite started playing while AirPlay active -> Stopping AirPlay" >> "$logfile"
                        sh /data/opt/station-airplay/service restart >/dev/null 2>&1 || true
                        sleep 1
                    fi
                fi
            fi
            sq_prev=$sq_now
        done
    ) &
    echo $! > "$base/mutex.pid"

    tail -n 0 -F "$airplay_log" 2>/dev/null | while IFS= read -r line; do
        case "$line" in
            *alice_airplay_state*playing=true*|*RTSP*RECORD*)
                date +%s > /tmp/airplay_priority_ts 2>/dev/null || true
                send_airplay_state "playing"
                echo "$(date '+%Y/%m/%d %H:%M:%S') [WATCHER] AirPlay started playing -> notified Porfiriy to pause Squeezelite" >> "$logfile"
                ;;
            *alice_airplay_state*playing=false*|*alice_airplay_state*connected=false*|*RTSP*TEARDOWN*)
                send_airplay_state "idle"
                echo "$(date '+%Y/%m/%d %H:%M:%S') [WATCHER] AirPlay idle -> notified Porfiriy" >> "$logfile"
                ;;
            *alice_ipc_state*state=1*|*alice_ipc_state*state=2*|*alice_ipc_state*state=3*)
                if [ "$in_dialog" -eq 0 ]; then
                    in_dialog=1
                    duck_music
                    send_state "listening"
                    echo "$(date '+%Y/%m/%d %H:%M:%S') [WATCHER] Alice listening -> ducked music & notified Porfiriy" >> "$logfile"
                fi
                # Перезапускаем аварийный 25-секундный сторожевой таймер
                start_watchdog
                ;;
            *alice_ipc_state*state=0*)
                if [ "$in_dialog" -eq 1 ]; then
                    in_dialog=0
                    cancel_watchdog
                    unduck_music
                    send_state "idle"
                    echo "$(date '+%Y/%m/%d %H:%M:%S') [WATCHER] Alice idle -> restored music & notified Porfiriy" >> "$logfile"
                fi
                ;;
        esac
    done
}

start() {
    if running; then
        echo "Alice Watcher already running (PID $pid)"
        return 0
    fi
    rm -f "$pidfile"
    mkdir -p "$base"
    ( run_watcher ) >>"$logfile" 2>&1 &
    echo $! > "$pidfile"
    sleep 1
    if running; then
        echo "Alice Watcher started (PID $(cat "$pidfile"))"
        return 0
    fi
    echo "Alice Watcher failed to start" >&2
    rm -f "$pidfile"
    return 1
}

stop() {
    if [ -s "$base/mutex.pid" ]; then
        mpid=$(cat "$base/mutex.pid" 2>/dev/null || true)
        [ -n "$mpid" ] && kill "$mpid" 2>/dev/null || true
        rm -f "$base/mutex.pid"
    fi
    if running; then
        kill "$pid" 2>/dev/null || true
        i=0
        while running && [ "$i" -lt 5 ]; do
            sleep 1
            i=$((i + 1))
        done
        if running; then
            kill -9 "$pid" 2>/dev/null || true
        fi
        rm -f "$pidfile"
        unduck_music
        echo "Alice Watcher stopped"
    else
        rm -f "$pidfile"
        unduck_music
        echo "Alice Watcher not running"
    fi
}

case "${1:-status}" in
    start) start ;;
    stop) stop ;;
    restart) stop; sleep 1; start ;;
    status)
        if running; then
            echo "Alice Watcher running (PID $pid)"
            exit 0
        else
            echo "Alice Watcher stopped"
            exit 1
        fi
        ;;
    *)
        echo "Usage: $0 {start|stop|restart|status}"
        exit 1
        ;;
esac
