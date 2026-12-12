#!/bin/sh
# Evaluate every infra/stack/envs/*.tfvars against the stack's variable declarations without AWS
# credentials (CI + local). `terraform validate` ignores tfvars, so a missing or misspelt variable
# would otherwise surface only at plan time, in the environment that has it.
#
#   scripts/check_tfvars.sh [path/to/infra]
set -eu
src=${1:-infra}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp -r "$src" "$work/infra"
cd "$work/infra/stack"
rm -rf .terraform
printf 'terraform {\n  backend "local" {}\n}\n' > backend_override.tf # throwaway copy only
terraform init -input=false >/dev/null
status=0
for f in envs/*.tfvars; do
  env=$(basename "$f" .tfvars)
  if out=$(echo 'var.environment' | terraform console -var-file="$f" 2>&1); then
    if [ "$out" = "\"$env\"" ]; then
      echo "ok   $f"
    else
      echo "FAIL $f sets environment = $out (file name says $env)"; status=1
    fi
  else
    echo "FAIL $f"; echo "$out"; status=1
  fi
done
exit $status
