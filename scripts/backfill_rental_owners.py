#!/usr/bin/env python3
"""Backfill único e idempotente de owner_id/owner_name em locações antigas (Issue #45 / FB-04).

Percorre `gamerent_rentals`, localiza itens sem `owner_id`, consulta `gamerent_games` pelo
`game_id` e grava `owner_id`/`owner_name`. Jogos já excluídos são ignorados sem erro.

Uso:
  python scripts/backfill_rental_owners.py --dry-run
  python scripts/backfill_rental_owners.py
"""

from __future__ import annotations

import argparse
import os
from typing import Any


def _scan_all(table: Any) -> list[dict]:
    items: list[dict] = []
    kwargs: dict[str, Any] = {}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            return items
        kwargs["ExclusiveStartKey"] = start_key


def backfill_tables(rentals_table: Any, games_table: Any, *, dry_run: bool = False) -> dict[str, int]:
    """Preenche owner_id/owner_name nas locações legadas usando a tabela de jogos."""
    stats = {"scanned": 0, "already_filled": 0, "updated": 0, "missing_game": 0}
    games_cache: dict[int, dict | None] = {}

    for item in _scan_all(rentals_table):
        stats["scanned"] += 1
        if str(item.get("owner_id") or "").strip():
            stats["already_filled"] += 1
            continue

        raw_gid = item.get("game_id")
        if raw_gid is None:
            stats["missing_game"] += 1
            continue
        gid = int(raw_gid)
        if gid not in games_cache:
            games_cache[gid] = games_table.get_item(Key={"id": gid}).get("Item")
        game = games_cache[gid]
        owner_id = str((game or {}).get("owner_id") or "").strip()
        if not owner_id:
            stats["missing_game"] += 1
            continue
        owner_name = str((game or {}).get("owner_name") or "")

        if not dry_run:
            rentals_table.update_item(
                Key={"rental_id": item["rental_id"]},
                UpdateExpression="SET owner_id = :oid, owner_name = :oname",
                ConditionExpression="attribute_exists(rental_id)",
                ExpressionAttributeValues={":oid": owner_id, ":oname": owner_name},
            )
        stats["updated"] += 1

    return stats


def _build_dynamodb():
    import boto3

    region = os.getenv("AWS_REGION", "sa-east-1")
    endpoint = os.getenv("DYNAMODB_ENDPOINT_URL") or None
    creds = (
        {
            "aws_access_key_id": os.getenv("AWS_ACCESS_KEY_ID", "local"),
            "aws_secret_access_key": os.getenv("AWS_SECRET_ACCESS_KEY", "local"),
        }
        if endpoint
        else {}
    )
    return boto3.resource("dynamodb", region_name=region, endpoint_url=endpoint, **creds)


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill idempotente de owner_id em gamerent_rentals.")
    parser.add_argument("--dry-run", action="store_true", help="Apenas contabiliza sem gravar no DynamoDB.")
    args = parser.parse_args()

    ddb = _build_dynamodb()
    rentals_name = os.getenv("RENTALS_TABLE_NAME", "gamerent_rentals")
    games_name = os.getenv("GAMES_TABLE_NAME", "gamerent_games")
    stats = backfill_tables(ddb.Table(rentals_name), ddb.Table(games_name), dry_run=args.dry_run)
    mode = "DRY-RUN" if args.dry_run else "APLICADO"
    print(f"[{mode}] {rentals_name}: {stats}")


if __name__ == "__main__":
    main()
