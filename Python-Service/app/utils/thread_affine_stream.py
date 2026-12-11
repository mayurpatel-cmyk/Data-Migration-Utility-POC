import asyncio
from concurrent.futures import ThreadPoolExecutor
from typing import AsyncIterator, Callable, Iterator


def stream_in_one_thread(factory: Callable[[], Iterator[str]]) -> AsyncIterator[str]:
    """
    Use for StreamingResponse bodies that read from a sqlite3 connection (or anything else bound to the thread
    that created it).

    Starlette iterates a plain generator with a *different* worker thread for every chunk, so a connection opened
    for the request and consumed by the generator raises
        sqlite3.ProgrammingError: SQLite objects created in a thread can only be used in that same thread
    AFTER the response headers / first row were already sent -> the browser saves a header-only ("blank") file.

    Here `factory()` is called inside one dedicated thread and every next() on the iterator it returns runs in
    that same thread, so open the connection INSIDE the factory / generator.
    """
    async def body() -> AsyncIterator[str]:
        loop = asyncio.get_running_loop()
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stream")
        done = object()
        iterator = None
        try:
            iterator = await loop.run_in_executor(executor, factory)
            while True:
                chunk = await loop.run_in_executor(executor, next, iterator, done)
                if chunk is done:
                    break
                yield chunk
        finally:
            if iterator is not None and hasattr(iterator, "close"):
                await loop.run_in_executor(executor, iterator.close)   # runs the generator's finally: -> conn.close()
            executor.shutdown(wait=False)

    return body()
