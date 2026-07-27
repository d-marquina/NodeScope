"""NodeScope practice OPC UA server — console wrapper.

The actual server lives in :class:`core.practice_server.PracticeServer`;
the NodeScope GUI embeds that same class in its Server tab. This script
is for running it *without* any GUI (e.g. on a teacher's machine).

It exposes an object called "Plant" with five factory variables:

    Plant/
    ├── Temperature  (Double, read-only)  sinusoidal oscillation + noise
    ├── Pressure     (Double, read-only)  ramp that resets when it peaks
    ├── TestLed      (Boolean, read-only) blinks every 3 seconds
    ├── Setpoint     (Double, writable)   free for clients to write
    └── Pump         (Boolean, writable)  free for clients to write

Run it with:

    python server.py              # listens on opc.tcp://0.0.0.0:4840
    python server.py --port 4841  # alternative port (e.g. if 4840 is busy)

Stop it with Ctrl+C.
"""

import argparse
import asyncio
import logging

from core import PracticeServer, PracticeServerError

logger = logging.getLogger("nodescope.server")


async def main(port: int) -> None:
    server = PracticeServer()
    try:
        await server.start(port)
    except PracticeServerError as exc:
        logger.error("%s", exc)
        return
    try:
        # The simulation runs in its own task; just keep the process alive.
        while True:
            await asyncio.sleep(3600)
    finally:
        await server.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="NodeScope practice OPC UA server")
    parser.add_argument(
        "--port", type=int, default=4840,
        help="TCP port to listen on (default: 4840)",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # asyncua logs a lot at INFO level; keep only its warnings and errors.
    logging.getLogger("asyncua").setLevel(logging.WARNING)

    try:
        asyncio.run(main(args.port))
    except KeyboardInterrupt:
        logger.info("Server stopped by user")
