"""Read device-level memory independently from allocator metrics in experiments."""
import asyncio


async def gpu_memory():
    try:
        process = await asyncio.create_subprocess_exec(
            "nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), 2)
        except TimeoutError:
            process.kill()
            await process.wait()
            return None
        used, total = map(int, stdout.decode().splitlines()[0].split(","))
        return {"used_mib": used, "total_mib": total}
    except (OSError, ValueError, IndexError):
        return None
