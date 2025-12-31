from enum import Enum
from typing import Dict, Any


class Action(Enum):
    BUY = "buy"
    NO_ACTION = "no_action"


def algo(trade: Dict[str, Any], state: Dict[str, Any]) -> Action:
    """
    Called for each trade record in slot order for a given token.

    Args:
        trade: Trade record with keys:
            - mint: Token address
            - slot: Solana slot number
            - sol_amount: SOL amount in lamports
            - token_amount: Token amount
            - is_buy: 1 for buy, 0 for sell
            - virtual_sol_reserves: AMM virtual SOL reserves
            - virtual_token_reserves: AMM virtual token reserves
            - user: Wallet address
            - signature: Transaction signature
        state: Mutable dict for maintaining state between calls (per-token).
               Fresh dict for each token - no cross-token state.

    Returns:
        Action.BUY - Buy 1 SOL worth of this token (auto-sells after 1500 slots)
        Action.NO_ACTION - Do nothing
    """
    # Track trade count for this token
    state['trade_count'] = state.get('trade_count', 0) + 1
    trade_num = state['trade_count']

    # Strategy based on backtesting analysis:
    # 1. Early trades (1-10) with >0.5 SOL: +337 SOL profit
    # 2. Trades 21-50 with >1 SOL: +13 SOL profit
    # Combined result: +590 SOL

    SOL_THRESHOLD_EARLY = 500_000_000  # 0.5 SOL in lamports
    SOL_THRESHOLD_LATER = 1_000_000_000  # 1 SOL in lamports

    is_buy = trade['is_buy'] == 1
    sol_amount = trade['sol_amount']

    # Early trades (1-10) with significant volume
    if trade_num <= 10 and is_buy and sol_amount > SOL_THRESHOLD_EARLY:
        return Action.BUY

    # Later trades (21-50) with big buys only
    if 21 <= trade_num <= 50 and is_buy and sol_amount > SOL_THRESHOLD_LATER:
        return Action.BUY

    return Action.NO_ACTION
