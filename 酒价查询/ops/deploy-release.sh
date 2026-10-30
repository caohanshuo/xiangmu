#!/usr/bin/env bash
# Apply a verified source manifest. Database rollback is a separate operation.
set -euo pipefail
umask 077
source_dir="${1:?Usage: deploy-release.sh STAGED_RELEASE}"
target_dir="/home/ubuntu/wine"
service="wine"
python="$target_dir/venv/bin/python"
stamp="$(date +%Y%m%d-%H%M%S-%N)"
backup_dir="/home/ubuntu/wine_backups/predeploy-$stamp"
exec 9>/home/ubuntu/wine_backups/.release.lock
flock -n 9 || { echo 'Another release is running' >&2; exit 1; }
test -f "$target_dir/.env"
systemctl is-active --quiet "$service"
"$python" "$source_dir/ops/release_files.py" verify "$source_dir"
"$python" "$source_dir/ops/verify_local_isolated.py"
install -d -m 700 "$backup_dir"
sudo -n systemctl start wine-backup.service
test "$(systemctl show wine-backup.service -p Result --value)" = success
cp -a "$target_dir/.env" "$backup_dir/production.env"
changed=0
rollback() {
  code=$?
  trap - ERR
  if [[ "$changed" = 1 ]]; then
    echo "RELEASE_FAILED: restoring source files from $backup_dir" >&2
    if "$python" "$source_dir/ops/release_files.py" rollback "$target_dir" "$backup_dir" \
       && sudo -n systemctl restart "$service"; then
      echo "CODE_ROLLBACK_OK:$backup_dir" >&2
    else
      echo "CODE_ROLLBACK_FAILED:$backup_dir" >&2
    fi
  fi
  exit "$code"
}
trap rollback ERR
changed=1
"$python" "$source_dir/ops/release_files.py" apply "$source_dir" "$target_dir" "$backup_dir"
sudo -n systemctl restart "$service"
for attempt in $(seq 1 20); do
  if curl -fsS --max-time 3 http://127.0.0.1:5000/ >/dev/null; then break; fi
  sleep 1
done
systemctl is-active --quiet "$service"
for route in / /admin/login /admin/register /s/main /static/region-picker.js /static/regions.json; do
  test "$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' "http://127.0.0.1:5000$route")" = 200
done
"$python" "$source_dir/ops/release_files.py" verify "$target_dir" --manifest "$source_dir/release-manifest.json"
trap - ERR
echo "DEPLOY_OK BACKUP:$backup_dir SERVICE:$service"
