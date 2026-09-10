"""Testing Hyperliquid new L2 feed."""

import asyncio
import json

import websockets
from loguru import logger

URL = "wss://api.hyperliquid.xyz/ws"


async def main():
    """Test the L2 feed by subscribing to a coin and receiving level updates."""
    async with websockets.connect(URL) as ws:
        await ws.send(
            json.dumps(
                {"method": "subscribe", "subscription": {"type": "l2Book", "coin": "#19251"}},
            )
        )
        # await ws.send(
        #     json.dumps(
        #         {"method": "subscribe", "subscription": {"type": "l2", "c": "#19251"}},
        #     )
        # )

        while True:
            msg = await ws.recv()
            msg_data = json.loads(msg)
            logger.debug(msg_data)
            if msg_data.get("channel") == "l2Book":
                sides = msg_data.get("data").get("levels")
                for side in sides:
                    for level in side:
                        logger.info(f"px - {level.get('px')} | sz - {level.get('sz')}")
                        break
                    logger.info("next")

            if msg_data.get("channel") == "l2":
                data = msg_data.get("data")
                s = data.get("s")
                u = data.get("u")
                if s is not None:
                    logger.info("Snapshot")
                    levels = s.get("levels")
                    [bids, asks] = levels
                    logger.info("Bids")
                    for bid in bids:
                        logger.info(f"px - {bid.get('px')} | sz - {bid.get('sz')}")
                    logger.info("Asks")
                    for ask in asks:
                        logger.info(f"px - {ask.get('px')} | sz - {ask.get('sz')}")

                if u is not None:
                    levels = u.get("l")
                    removes = u.get("r")
                    [bid_updates, ask_updates] = levels
                    [bid_removes, ask_removes] = removes
                    if bid_updates or ask_updates or bid_removes or ask_removes:
                        logger.info("Update")
                    if bid_updates:
                        logger.info("Bid Updates")
                    for bid_update in bid_updates:
                        logger.info(f"px - {bid_update.get('p')} | sz - {bid_update.get('s')}")

                    if ask_updates:
                        logger.info("Ask Updates")
                    for ask_update in ask_updates:
                        logger.info(f"px - {ask_update.get('p')} | sz - {ask_update.get('s')}")

                    if bid_removes:
                        logger.info("Bid Removes")
                    for bid_remove in bid_removes:
                        logger.info(f"remove - {bid_remove}")

                    if ask_removes:
                        logger.info("Ask Removes")
                    for ask_remove in ask_removes:
                        logger.info(f"remove - {ask_remove}")
                # [bids],[asks]


asyncio.run(main())
