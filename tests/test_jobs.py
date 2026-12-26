import asyncio

from sanad.core.jobs import Job, JobRunner, Permanent, enqueue
from sanad.services import Services


async def add(services: Services, kind: str, **more: object) -> None:
    async with services.db.transaction() as conn:
        await enqueue(conn, kind, **more)  # type: ignore[arg-type]


async def test_two_workers_never_take_the_same_job(services: Services) -> None:
    done: list[int] = []

    async def work(job: Job) -> None:
        await asyncio.sleep(0.01)
        done.append(job.id)

    runners = [JobRunner(services.db) for _ in range(3)]
    for r in runners:
        r.on("count", work)
    for _ in range(12):
        await add(services, "count")

    async def drain(r: JobRunner) -> None:
        while await r.run_one():
            pass

    await asyncio.gather(*(drain(r) for r in runners))
    assert len(done) == len(set(done)) == 12


async def test_a_job_that_waits_already_is_not_added_twice(services: Services) -> None:
    await add(services, "exam_again", dedupe="bot-1")
    await add(services, "exam_again", dedupe="bot-1")
    assert await services.db.fetchval("SELECT count(*) FROM job") == 1


async def test_failures_are_repeated_later_and_end(services: Services) -> None:
    runner = JobRunner(services.db)

    async def broken(job: Job) -> None:
        raise RuntimeError("no luck")

    runner.on("broken", broken)
    await add(services, "broken", max_attempts=2)
    assert await runner.run_one()
    row = await services.db.fetchrow("SELECT status, last_error, run_at > now() AS later FROM job")
    assert row is not None
    assert (row["status"], row["later"]) == ("queued", True)
    assert "no luck" in row["last_error"]
    assert not await runner.run_one()  # not before its time
    await services.db.execute("UPDATE job SET run_at = now()")
    assert await runner.run_one()
    assert await services.db.fetchval("SELECT status FROM job") == "dead"


async def test_what_cannot_work_is_not_repeated(services: Services) -> None:
    runner = JobRunner(services.db)

    async def never(job: Job) -> None:
        raise Permanent("gone")

    runner.on("never", never)
    await add(services, "never")
    await runner.run_one()
    assert await services.db.fetchval("SELECT status FROM job") == "dead"


async def test_the_job_of_a_dead_worker_is_taken_over(services: Services) -> None:
    done: list[int] = []

    async def work(job: Job) -> None:
        done.append(job.attempts)

    await add(services, "count")
    await services.db.execute(
        "UPDATE job SET status = 'running', attempts = 1, locked_by = 'gone', lease_until = now() - interval '1 second'"
    )
    runner = JobRunner(services.db)
    runner.on("count", work)
    assert await runner.run_one()
    assert done == [2]
