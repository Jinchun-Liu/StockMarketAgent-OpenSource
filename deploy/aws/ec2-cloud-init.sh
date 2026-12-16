#!/usr/bin/env bash
set -euo pipefail
checkout=${SMA_CHECKOUT:-/opt/stockmarketagent}
if [[ ! -f "$checkout/deploy/aws/ec2-bootstrap.sh" ]]; then
    echo "Expected a provisioned StockMarketAgent checkout at $checkout" >&2
    exit 1
fi
exec bash "$checkout/deploy/aws/ec2-bootstrap.sh"
