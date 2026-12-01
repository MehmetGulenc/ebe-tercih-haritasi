#!/usr/bin/env bash
# EbeRadar kalıcı veri dosyalarını doğrular, commit eder ve push yarışına karşı
# rebase + yeniden deneme ile uzak depoya gönderir.
#
# Kullanım: persist_data.sh "<commit mesajı>"
# Ortam:   DATA_DIR (vars. data), PUSH_REMOTE (vars. origin), PUSH_BRANCH (vars. geçerli dal),
#          PUSH_ATTEMPTS (vars. 4)
# Çıkış:   0 = commit+push edildi veya değişiklik yok, 1 = geçersiz JSON / push başarısız.
set -euo pipefail

MSG="${1:?commit mesajı gerekli}"
DATA_DIR="${DATA_DIR:-data}"
REMOTE="${PUSH_REMOTE:-origin}"
BRANCH="${PUSH_BRANCH:-$(git rev-parse --abbrev-ref HEAD)}"
ATTEMPTS="${PUSH_ATTEMPTS:-4}"

# Çekirdek sözleşmesindeki kalıcı durum dosyaları.
FILES=(
  "$DATA_DIR/radar_feed.json"
  "$DATA_DIR/official_archive.json"
  "$DATA_DIR/source_status.json"
  "$DATA_DIR/future_hospitals.json"
  "$DATA_DIR/notification_state.json"
)

# Yarım yazılmış/bozuk JSON asla commit edilmez.
present=()
for f in "${FILES[@]}"; do
  [ -f "$f" ] && present+=("$f")
done
if [ -d "$DATA_DIR/legacy_backup" ]; then
  while IFS= read -r -d '' f; do present+=("$f"); done < <(find "$DATA_DIR/legacy_backup" -type f -name '*.json' -print0)
fi
if [ "${#present[@]}" -eq 0 ]; then
  echo "::warning::Kalıcı veri dosyası bulunamadı; commit atlanıyor."
  exit 0
fi
python3 - "${present[@]}" <<'PY'
import json, sys
bad = []
for path in sys.argv[1:]:
    try:
        with open(path, encoding="utf-8") as fh:
            json.load(fh)
    except Exception as exc:  # noqa: BLE001 — her hatayı raporla
        bad.append(f"{path}: {exc.__class__.__name__}")
if bad:
    print("::error::Geçersiz JSON, commit yapılmadı: " + "; ".join(bad))
    sys.exit(1)
PY

git add -- "${present[@]}"
if git diff --cached --quiet; then
  echo "Kalıcı veride değişiklik yok."
  exit 0
fi
git commit -m "$MSG" --quiet
echo "Commit: $(git rev-parse --short HEAD) — $MSG"

for i in $(seq 1 "$ATTEMPTS"); do
  if git push "$REMOTE" "HEAD:$BRANCH" --quiet; then
    echo "Push başarılı (deneme $i)."
    exit 0
  fi
  echo "Push reddedildi (deneme $i/$ATTEMPTS); uzak dal üzerine rebase ediliyor."
  git fetch "$REMOTE" "$BRANCH" --quiet
  if ! git rebase "$REMOTE/$BRANCH" --quiet; then
    git rebase --abort || true
    echo "::error::Rebase çakışması: kalıcı veri uzak değişiklikle birleştirilemedi."
    exit 1
  fi
  sleep $((i * 2))
done
echo "::error::Push $ATTEMPTS denemede başarısız."
exit 1
