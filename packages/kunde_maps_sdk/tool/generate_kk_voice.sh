#!/bin/sh
# Regenerate the bundled Kazakh navigation clips (assets/voice/kk) with the espeak-ng `kk` voice.
# The clip set is finite by design: 8 action phrases + spelled-out distance parts (see kkClipsFor in
# lib/src/voice.dart — keep the two in sync). espeak-ng output is robotic but phonetically Kazakh;
# replace these files with studio recordings to upgrade quality without any code change (same names).
# Usage: sh tool/generate_kk_voice.sh [output-dir]   (requires docker, or espeak-ng + ffmpeg on PATH)
set -eu
OUT="${1:-assets/voice/kk}"
mkdir -p "$OUT"
if command -v docker >/dev/null 2>&1; then
  docker run --rm -v "$PWD/$OUT:/out" debian:12-slim sh -s <<'EOF'
apt-get update -qq && apt-get install -y -qq espeak-ng ffmpeg >/dev/null 2>&1
gen(){ espeak-ng -v kk -s 150 -w /tmp/x.wav "$2"; ffmpeg -y -v error -i /tmp/x.wav -codec:a libmp3lame -b:a 64k "/out/$1.mp3"; }
gen straight "Тура жүріңіз"
gen right "Оңға бұрылыңыз"
gen left "Солға бұрылыңыз"
gen uturn "Кері бұрылыңыз"
gen roundabout "Айналмалы қозғалысқа кіріңіз"
gen exit "Түсіңіз"
gen destination "Межелі орын алда"
gen arrived "Межелі жерге жеттіңіз"
gen suffix "метрден кейін,"
gen hundred "жүз"
gen thousand "мың"
gen n1 "бір"; gen n2 "екі"; gen n3 "үш"; gen n4 "төрт"; gen n5 "бес"
gen n6 "алты"; gen n7 "жеті"; gen n8 "сегіз"; gen n9 "тоғыз"
gen t10 "он"; gen t20 "жиырма"; gen t30 "отыз"; gen t40 "қырық"; gen t50 "елу"
gen t60 "алпыс"; gen t70 "жетпіс"; gen t80 "сексен"; gen t90 "тоқсан"
EOF
else
  gen(){ espeak-ng -v kk -s 150 -w /tmp/x.wav "$2"; ffmpeg -y -v error -i /tmp/x.wav -codec:a libmp3lame -b:a 64k "$OUT/$1.mp3"; }
  gen straight "Тура жүріңіз"; gen right "Оңға бұрылыңыз"; gen left "Солға бұрылыңыз"
  gen uturn "Кері бұрылыңыз"; gen roundabout "Айналмалы қозғалысқа кіріңіз"; gen exit "Түсіңіз"
  gen destination "Межелі орын алда"; gen arrived "Межелі жерге жеттіңіз"; gen suffix "метрден кейін,"
  gen hundred "жүз"; gen thousand "мың"
  gen n1 "бір"; gen n2 "екі"; gen n3 "үш"; gen n4 "төрт"; gen n5 "бес"
  gen n6 "алты"; gen n7 "жеті"; gen n8 "сегіз"; gen n9 "тоғыз"
  gen t10 "он"; gen t20 "жиырма"; gen t30 "отыз"; gen t40 "қырық"; gen t50 "елу"
  gen t60 "алпыс"; gen t70 "жетпіс"; gen t80 "сексен"; gen t90 "тоқсан"
fi
echo "Wrote clips to $OUT"
