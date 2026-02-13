#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

LOG_DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$LOG_DIR/bot.log"

if [ ! -f "$LOG" ]; then
  echo "❗ Файл логов не найден: $LOG"
  exit 1
fi

echo "=============================="
echo "Последние 200 строк: $LOG"
echo "=============================="
tail -n 200 "$LOG" || true
echo

echo "=============================="
echo "Коротко (ERROR/CRITICAL):"
echo "=============================="
grep -nE '\| (ERROR|CRITICAL) \|' "$LOG" | tail -n 100 || true
echo

echo "=============================="
echo "Последний traceback (если есть):"
echo "=============================="
# Печатаем последний блок Traceback ... до первой пустой строки после него
awk '
/Traceback \(most recent call last\):/ {tb=1; buf="";}
/Traceback \(most recent call last\):/ {buf=$0 ORS; next}
tb==1 {buf=buf $0 ORS; if ($0 ~ /^$/) {last=buf; tb=0}}
END {if (last!="") print last; else print "Traceback не найден."}
' "$LOG"
echo

echo "=============================="
echo "Подсказка:"
echo "• Если часто 'Сеть/Таймаут' — это интернет. Бот сам перезапускается."
echo "• Если видишь 'Запрос' — обычно проблема с удалением/редактированием сообщений (нет прав)."
echo "=============================="
