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
    # TODO: Implement your trading strategy here
    return Action.NO_ACTION
