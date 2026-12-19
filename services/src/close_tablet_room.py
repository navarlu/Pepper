"""Close the dedicated tablet room after the dispatcher and audio clients stop."""

import asyncio

from livekit import api
from orchestrator import ExperimentOrchestrator, _load_root_env


async def close_room():
    _load_root_env()
    room = ExperimentOrchestrator()
    client = room._lkapi()
    try:
        # An empty room may already have expired.
        rooms = await client.room.list_rooms(api.ListRoomsRequest(names=[room.room_name]))
        if rooms.rooms:
            # Give the worker a bounded chance to finish its close events
            # after the mic leaves. A stuck job is disconnected by deletion.
            for _ in range(6):
                result = await client.room.list_participants(api.ListParticipantsRequest(room=room.room_name))
                if not result.participants:
                    break
                await asyncio.sleep(0.15)
            await client.room.delete_room(api.DeleteRoomRequest(room=room.room_name))
            print(f"[tablet] closed room={room.room_name}", flush=True)
    finally:
        await client.aclose()


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(close_room(), timeout=8))
