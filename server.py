"""NodeScope practice OPC UA server.

A small, self-contained OPC UA server meant for learning. It exposes one
object called "Plant" with four variables that a client can browse, read,
subscribe to, and (for two of them) write:

    Plant/
    ├── Temperature  (Double, read-only)  sinusoidal oscillation + noise
    ├── Pressure     (Double, read-only)  ramp that resets when it peaks
    ├── TestLed      (Boolean, read-only) blinks every 3 seconds
    ├── Setpoint     (Double, writable)   free for clients to write
    └── Pump         (Boolean, writable)  free for clients to write

The simulation loop updates the read-only variables once per second
(TestLed only toggles every third tick — think of it as a blinking
status LED you could wire to a real indicator).

Run it with:

    python server.py            # listens on opc.tcp://0.0.0.0:4840
    python server.py --port 4841  # alternative port (e.g. if 4840 is busy)

Stop it with Ctrl+C.
"""

import argparse
import asyncio
import logging
import math
import random

from asyncua import Node, Server, ua

# The namespace URI uniquely identifies *our* nodes inside the server's
# address space. Clients look up its index to address the Plant variables.
NAMESPACE_URI = "http://nodescope.demo"

# Simulation constants (kept as names so the loop below reads like prose).
TEMPERATURE_BASE = 20.0     # °C, center of the oscillation
TEMPERATURE_AMPLITUDE = 5.0  # °C, height of the sine wave
TEMPERATURE_PERIOD = 60.0   # seconds for one full oscillation
TEMPERATURE_NOISE = 0.2     # standard deviation of the added noise

PRESSURE_MIN = 1.0          # bar, ramp start
PRESSURE_MAX = 3.0          # bar, ramp reset threshold
PRESSURE_STEP = 0.05        # bar added on every tick

LED_TOGGLE_INTERVAL = 3.0   # seconds between TestLed state changes

SIMULATION_INTERVAL = 1.0   # seconds between updates

logger = logging.getLogger("nodescope.server")


async def build_address_space(server: Server) -> dict[str, Node]:
    """Create the Plant object and its variables; return them by name."""
    namespace_index = await server.register_namespace(NAMESPACE_URI)

    # Objects are folders for related variables. Plant hangs directly from
    # the standard "Objects" node, so any client will find it right away.
    plant = await server.nodes.objects.add_object(namespace_index, "Plant")

    temperature = await plant.add_variable(
        namespace_index, "Temperature", TEMPERATURE_BASE, ua.VariantType.Double
    )
    pressure = await plant.add_variable(
        namespace_index, "Pressure", PRESSURE_MIN, ua.VariantType.Double
    )
    test_led = await plant.add_variable(
        namespace_index, "TestLed", False, ua.VariantType.Boolean
    )
    setpoint = await plant.add_variable(
        namespace_index, "Setpoint", 50.0, ua.VariantType.Double
    )
    pump = await plant.add_variable(
        namespace_index, "Pump", False, ua.VariantType.Boolean
    )

    # Variables are read-only for clients unless explicitly made writable.
    # Temperature and Pressure stay read-only on purpose: trying to write
    # them is a useful error case for students to observe.
    await setpoint.set_writable()
    await pump.set_writable()

    logger.info("Address space ready (namespace index %d)", namespace_index)
    return {
        "temperature": temperature,
        "pressure": pressure,
        "test_led": test_led,
        "setpoint": setpoint,
        "pump": pump,
    }


async def run_simulation(variables: dict[str, Node]) -> None:
    """Update the read-only variables once per second, forever."""
    elapsed = 0.0     # seconds since the simulation started
    pressure = PRESSURE_MIN
    led_on = False

    while True:
        await asyncio.sleep(SIMULATION_INTERVAL)
        elapsed += SIMULATION_INTERVAL

        # Temperature: a slow sine wave plus a little gaussian noise, so
        # subscription clients always see the value change.
        temperature = (
            TEMPERATURE_BASE
            + TEMPERATURE_AMPLITUDE * math.sin(2 * math.pi * elapsed / TEMPERATURE_PERIOD)
            + random.gauss(0.0, TEMPERATURE_NOISE)
        )

        # Pressure: a linear ramp that snaps back to the minimum when it
        # reaches the maximum (a sawtooth wave).
        pressure += PRESSURE_STEP
        if pressure >= PRESSURE_MAX:
            pressure = PRESSURE_MIN

        await variables["temperature"].write_value(temperature)
        await variables["pressure"].write_value(pressure)

        # TestLed: toggles every LED_TOGGLE_INTERVAL seconds (a slow blink,
        # like a status LED on a control cabinet).
        if elapsed % LED_TOGGLE_INTERVAL == 0:
            led_on = not led_on
            await variables["test_led"].write_value(led_on)

        logger.debug(
            "tick t=%.0fs T=%.2f P=%.2f LED=%s", elapsed, temperature, pressure, led_on
        )


async def main(port: int) -> None:
    server = Server()
    await server.init()
    server.set_endpoint(f"opc.tcp://0.0.0.0:{port}")
    server.set_server_name("NodeScope Practice Server")

    variables = await build_address_space(server)

    # "async with server" starts listening and shuts down cleanly on exit.
    async with server:
        logger.info("Server listening on opc.tcp://0.0.0.0:%d", port)
        await run_simulation(variables)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="NodeScope practice OPC UA server")
    parser.add_argument(
        "--port", type=int, default=4840,
        help="TCP port to listen on (default: 4840)",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # asyncua logs a lot at INFO level; keep only its warnings and errors.
    logging.getLogger("asyncua").setLevel(logging.WARNING)

    try:
        asyncio.run(main(args.port))
    except KeyboardInterrupt:
        logger.info("Server stopped by user")
