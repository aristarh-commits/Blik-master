#!/bin/sh
# Копия базы сразу после запуска и потом раз в сутки.
# Файл появляется под своим именем, только если выгрузка закончилась успешно.
while true; do
  name="/backups/blik-$(date +%Y-%m-%d-%H%M).dump"
  if pg_dump --format=custom --file="$name.part"; then
    mv "$name.part" "$name"
    ls -1t /backups/blik-*.dump | tail -n +15 | xargs -r rm --
    echo "готово: $name"
  else
    rm -f "$name.part"
    echo "копия не удалась" >&2
  fi
  [ "$1" = "once" ] && exit
  sleep 86400
done
