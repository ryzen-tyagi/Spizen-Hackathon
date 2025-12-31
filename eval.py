#!/usr/bin/env python3
"""
Pumpfun Trading Contest Evaluation Engine

Evaluates trading algorithms by streaming trade records and calculating profits.
"""

import argparse
import csv
import sys
from dataclasses import dataclass
from multiprocessing import Pool
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import duckdb
from tqdm import tqdm

from algo import Action, algo

# Constants
LOOKAHEAD_SLOTS = 1500
NUM_WORKERS = 8
SOL_DECIMALS = 1_000_000_000  # 1 SOL = 1e9 lamports


@dataclass
class BuyRecord:
    """Tracks an open buy position."""
    entry_slot: int
    tokens_bought: float
    entry_v_sol: int
    entry_v_token: int
    prev_trade: Dict[str, Any]  # Trade record just before this buy


@dataclass
class TradeResult:
    """Result of a completed trade (buy + sell)."""
    mint: str
    entry_slot: int
    exit_slot: int
    sol_in: float
    sol_out: float
    profit: float


def load_jsonl_to_duckdb(jsonl_path: str, db_path: str) -> None:
    """Load JSONL file into DuckDB using native JSON reading for speed."""
    conn = duckdb.connect(db_path)

    print(f"Loading {Path(jsonl_path).name}...", flush=True)

    # Use DuckDB's native JSON reader - much faster than Python parsing
    conn.execute(f"""
        CREATE TABLE trades AS
        SELECT
            signature::VARCHAR AS signature,
            tx_index::INTEGER AS tx_index,
            mint::VARCHAR AS mint,
            slot::BIGINT AS slot,
            COALESCE(sol_amount::BIGINT, 0) AS sol_amount,
            COALESCE(token_amount::BIGINT, 0) AS token_amount,
            is_buy::INTEGER AS is_buy,
            "user"::VARCHAR AS "user",
            COALESCE(timestamp::BIGINT, 0) AS timestamp,
            COALESCE(virtual_sol_reserves::BIGINT, 0) AS virtual_sol_reserves,
            COALESCE(virtual_token_reserves::BIGINT, 0) AS virtual_token_reserves,
            COALESCE(real_sol_reserves::BIGINT, 0) AS real_sol_reserves,
            COALESCE(real_token_reserves::BIGINT, 0) AS real_token_reserves,
            COALESCE(fee::BIGINT, 0) AS fee,
            COALESCE(creator_fee::BIGINT, 0) AS creator_fee,
            ix_name::VARCHAR AS ix_name,
            COALESCE(block_time::BIGINT, 0) AS block_time
        FROM read_json_auto('{jsonl_path}', maximum_object_size=10485760)
    """)

    record_count = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
    print(f"Loaded {record_count:,} records", flush=True)

    # Create index for efficient queries
    print("Creating indexes...", flush=True)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mint_slot ON trades(mint, slot)")

    # Create tokens table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tokens AS
        SELECT DISTINCT mint FROM trades
    """)

    token_count = conn.execute("SELECT COUNT(*) FROM tokens").fetchone()[0]
    print(f"Found {token_count:,} unique tokens", flush=True)

    conn.close()


def calculate_tokens_bought(sol_in: float, v_sol: int, v_token: int) -> float:
    """
    Calculate tokens received for a given SOL input using constant product AMM.

    Formula: tokens_out = v_token * sol_in / (v_sol + sol_in)
    """
    if v_sol + sol_in <= 0:
        return 0.0
    return v_token * sol_in / (v_sol + sol_in)


def calculate_sol_out(tokens_in: float, v_sol: int, v_token: int) -> float:
    """
    Calculate SOL received for selling tokens using constant product AMM.

    Formula: sol_out = v_sol * tokens_in / (v_token + tokens_in)
    """
    if v_token + tokens_in <= 0:
        return 0.0
    return v_sol * tokens_in / (v_token + tokens_in)


def process_token(db_path: str, mint: str) -> Tuple[List[TradeResult], int]:
    """
    Process all trades for a single token, running the algo and tracking results.

    Returns:
        Tuple of (list of completed trade results, count of excluded positions)
    """
    conn = duckdb.connect(db_path, read_only=True)

    # Get all trades for this token ordered by slot, then tx_index
    trades = conn.execute("""
        SELECT * FROM trades
        WHERE mint = ?
        ORDER BY slot, tx_index
    """, [mint]).fetchall()

    # Get column names
    columns = [desc[0] for desc in conn.description]
    conn.close()

    # Convert to list of dicts
    trade_dicts = [dict(zip(columns, row)) for row in trades]

    if not trade_dicts:
        return [], 0

    state: Dict[str, Any] = {}
    open_positions: List[BuyRecord] = []
    results: List[TradeResult] = []
    excluded_count = 0
    prev_trade: Optional[Dict[str, Any]] = None

    for trade in trade_dicts:
        current_slot = trade['slot']

        # Check for exits first - positions that have reached 1500 slots
        positions_to_close = []
        for i, pos in enumerate(open_positions):
            if current_slot >= pos.entry_slot + LOOKAHEAD_SLOTS:
                positions_to_close.append(i)

        # Close positions in reverse order to maintain indices
        for i in reversed(positions_to_close):
            pos = open_positions.pop(i)

            # Use the previous trade's reserves for exit price calculation
            if prev_trade is not None:
                exit_v_sol = prev_trade['virtual_sol_reserves']
                exit_v_token = prev_trade['virtual_token_reserves']
                exit_slot = prev_trade['slot']

                sol_out_lamports = calculate_sol_out(pos.tokens_bought, exit_v_sol, exit_v_token)
                sol_out = sol_out_lamports / SOL_DECIMALS
                sol_in = 1.0
                profit = sol_out - sol_in

                results.append(TradeResult(
                    mint=mint,
                    entry_slot=pos.entry_slot,
                    exit_slot=exit_slot,
                    sol_in=sol_in,
                    sol_out=sol_out,
                    profit=profit,
                ))
            else:
                # No previous trade to use for exit - shouldn't happen but handle it
                excluded_count += 1

        # Run algo to check for buy signal
        action = algo(trade, state)

        if action == Action.BUY:
            v_sol = trade['virtual_sol_reserves']
            v_token = trade['virtual_token_reserves']

            # Calculate tokens bought for 1 SOL
            sol_in_lamports = SOL_DECIMALS  # 1 SOL
            tokens_bought = calculate_tokens_bought(sol_in_lamports, v_sol, v_token)

            open_positions.append(BuyRecord(
                entry_slot=current_slot,
                tokens_bought=tokens_bought,
                entry_v_sol=v_sol,
                entry_v_token=v_token,
                prev_trade=trade,
            ))

        prev_trade = trade

    # Any remaining open positions couldn't exit within 1500 slots - exclude them
    excluded_count += len(open_positions)

    return results, excluded_count


def worker(args: Tuple[str, str]) -> Tuple[List[TradeResult], int]:
    """
    Worker process that handles a single token.

    Args:
        args: Tuple of (db_path, token mint to process)

    Returns:
        Tuple of (trade results for this token, excluded count)
    """
    db_path, mint = args
    return process_token(db_path, mint)


def write_csv(results: List[TradeResult], path: str) -> None:
    """Write trade results to CSV file."""
    with open(path, 'w', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['mint', 'entry_slot', 'exit_slot', 'sol_in', 'sol_out', 'profit'])
        for r in results:
            writer.writerow([r.mint, r.entry_slot, r.exit_slot, r.sol_in, f"{r.sol_out:.9f}", f"{r.profit:.9f}"])
    print(f"Wrote {len(results)} trades to {path}")


def print_summary(results: List[TradeResult], excluded_count: int) -> None:
    """Print summary statistics to console."""
    print("\n" + "=" * 50)
    print("EVALUATION RESULTS")
    print("=" * 50)

    if not results:
        print("No trades executed.")
        print(f"Trades excluded (no exit within {LOOKAHEAD_SLOTS} slots): {excluded_count}")
        return

    total_trades = len(results)
    profitable = [r for r in results if r.profit > 0]
    losing = [r for r in results if r.profit < 0]
    breakeven = [r for r in results if r.profit == 0]

    total_profit = sum(r.profit for r in results)
    avg_profit = total_profit / total_trades if total_trades > 0 else 0

    best_trade = max(results, key=lambda r: r.profit)
    worst_trade = min(results, key=lambda r: r.profit)

    print(f"Total trades executed: {total_trades:,}")
    print(f"  Profitable: {len(profitable):,} ({100*len(profitable)/total_trades:.1f}%)")
    print(f"  Losing: {len(losing):,} ({100*len(losing)/total_trades:.1f}%)")
    print(f"  Breakeven: {len(breakeven):,} ({100*len(breakeven)/total_trades:.1f}%)")
    print()
    print(f"Total profit: {total_profit:+.6f} SOL")
    print(f"Average profit/trade: {avg_profit:+.9f} SOL")
    print()
    print(f"Best trade: {best_trade.profit:+.6f} SOL (mint: {best_trade.mint[:8]}...)")
    print(f"Worst trade: {worst_trade.profit:+.6f} SOL (mint: {worst_trade.mint[:8]}...)")
    print()
    print(f"Trades excluded (no exit within {LOOKAHEAD_SLOTS} slots): {excluded_count}")
    print("=" * 50)


def run_evaluation(jsonl_path: str, db_path: str, num_workers: int, output_csv: str) -> None:
    """Main evaluation orchestrator."""

    # Check if DB needs to be created
    if not Path(db_path).exists():
        load_jsonl_to_duckdb(jsonl_path, db_path)
    else:
        print(f"Using existing database: {db_path}", flush=True)

    # Get all tokens
    conn = duckdb.connect(db_path, read_only=True)
    tokens = [row[0] for row in conn.execute("SELECT mint FROM tokens").fetchall()]
    conn.close()

    print(f"Processing {len(tokens)} tokens with {num_workers} workers...", flush=True)

    # Create worker args for each token
    worker_args = [(db_path, mint) for mint in tokens]

    # Run workers with progress bar
    all_results: List[TradeResult] = []
    total_excluded = 0

    if num_workers > 1 and len(worker_args) > 1:
        with Pool(num_workers) as pool:
            for results, excluded in tqdm(
                pool.imap_unordered(worker, worker_args),
                total=len(tokens),
                desc="Processing tokens",
                unit=" tokens"
            ):
                all_results.extend(results)
                total_excluded += excluded
    else:
        # Single worker mode
        for args in tqdm(worker_args, desc="Processing tokens", unit=" tokens"):
            results, excluded = worker(args)
            all_results.extend(results)
            total_excluded += excluded

    # Sort results by entry slot for consistent output
    all_results.sort(key=lambda r: (r.entry_slot, r.mint))

    # Output
    write_csv(all_results, output_csv)
    print_summary(all_results, total_excluded)


def main():
    parser = argparse.ArgumentParser(
        description="Evaluate pumpfun trading algorithms",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument(
        "--input", "-i",
        help="Path to JSONL file with trade data (optional if database exists)"
    )
    parser.add_argument(
        "--db",
        default="trades.duckdb",
        help="Path to DuckDB database file"
    )
    parser.add_argument(
        "--workers", "-w",
        type=int,
        default=NUM_WORKERS,
        help="Number of parallel workers"
    )
    parser.add_argument(
        "--output", "-o",
        default="trades.csv",
        help="Output CSV file path"
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Force reload of JSONL into database"
    )

    args = parser.parse_args()

    # Validate: need either existing database or input file
    if not Path(args.db).exists():
        if not args.input:
            print("Error: No database found. Provide --input to create one.", file=sys.stderr)
            sys.exit(1)
        if not Path(args.input).exists():
            print(f"Error: Input file not found: {args.input}", file=sys.stderr)
            sys.exit(1)

    # Force reload if requested
    if args.reload and Path(args.db).exists():
        print(f"Removing existing database: {args.db}")
        Path(args.db).unlink()

    run_evaluation(args.input, args.db, args.workers, args.output)


if __name__ == "__main__":
    main()
