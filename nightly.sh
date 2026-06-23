#!/bin/zsh
# vault-brain — nächtlicher Daemon (GBrain "dream cycle" 24/7)
# Re-Index → Dream-Sweep → (optional) Morgen-Briefing. Läuft per Cron, z.B. 03:00.
# Voraussetzung macOS: /usr/sbin/cron braucht "Full Disk Access" (siehe CRON-SETUP unten),
# sonst kann cron den iCloud-Vault nicht lesen.

export PATH="~/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

VAULT="~/Obsidian/Vault"
DIR="~/.claude/skills/vault-brain"
LOG="$DIR/.daemon.log"

exec >> "$LOG" 2>&1
echo "================ $(date '+%Y-%m-%d %H:%M:%S') — nightly start ================"

# 1) Re-Index (inkrementell — nur geänderte Notizen)
echo "[1/3] Re-Index (embed / db / graph)…"
python3 "$DIR/embed.py" --build  --vault "$VAULT" || echo "  embed FEHLER"
python3 "$DIR/db.py"    --rebuild --vault "$VAULT" || echo "  db FEHLER"
python3 "$DIR/graph.py" --build  --vault "$VAULT" || echo "  graph FEHLER"

# 2) Dream-Sweep → _Brain/Daily-Gaps.md (recent / stale / orphans / dupes / backlinks / contradictions)
echo "[2/3] Dream-Sweep…"
python3 "$DIR/dream.py" --vault "$VAULT" --write || echo "  dream FEHLER"

# 3) Morgen-Briefing: Claude fasst den Gap-Report aktionierbar zusammen (nutzt Max-Abo, 0€).
#    Aktiviert sich automatisch, sobald think.py existiert; sonst übersprungen.
echo "[3/3] Briefing…"
if [ -f "$DIR/think.py" ]; then
  python3 "$DIR/think.py" \
    "Lies _Brain/Daily-Gaps.md und erstelle ein prägnantes Morgen-Briefing (max 250 Wörter): die wichtigsten offenen Gaps, veralteten Notizen und isoliertes Wissen — priorisiert nach Aktionierbarkeit." \
    --save --vault "$VAULT" || echo "  briefing FEHLER"
else
  echo "  think.py noch nicht da — Briefing übersprungen"
fi

echo "================ $(date '+%Y-%m-%d %H:%M:%S') — nightly done ================"
echo
