import asyncio
import unittest

from pronunciation_mapper.v2 import (
    AgenticPronunciationMapper,
    DecisionAction,
    ProviderResponse,
    ProviderSelection,
    ReasonCode,
)


class BlockingKeepProvider:
    name = "blocking-keep"
    model = "fixture"

    def __init__(self):
        self.active = 0
        self.call_count = 0
        self.max_active = 0
        self.two_active = asyncio.Event()
        self.release = asyncio.Event()

    async def decide(self, request):
        self.call_count += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        if self.active >= 2:
            self.two_active.set()
        try:
            await self.release.wait()
            selections = tuple(
                ProviderSelection(
                    span_id=span.id,
                    action=DecisionAction.KEEP,
                    candidate_id=None,
                    confidence=1.0,
                    reason_code=ReasonCode.AMBIGUOUS,
                )
                for span in request.spans
            )
            return ProviderResponse(selections, self.name, self.model)
        finally:
            self.active -= 1


class CountingProvider:
    name = "counting"
    model = "fixture"

    def __init__(self):
        self.call_count = 0

    async def decide(self, request):
        self.call_count += 1
        return ProviderResponse((), self.name, self.model)


class FailingAndBlockingProvider:
    name = "failing-and-blocking"
    model = "fixture"

    def __init__(self):
        self.blocking_started = asyncio.Event()
        self.blocking_cancelled = asyncio.Event()

    async def decide(self, request):
        if request.text == "트랜잭숑":
            await self.blocking_started.wait()
            raise RuntimeError("provider contract bug")
        self.blocking_started.set()
        try:
            await asyncio.Future()
        finally:
            self.blocking_cancelled.set()


class TestAgenticPronunciationMapperBatch(unittest.IsolatedAsyncioTestCase):
    async def test_rewrite_many_preserves_input_order(self):
        provider = CountingProvider()
        mapper = AgenticPronunciationMapper(
            ["customer", "server", "transaction"],
            custom_mappings={
                "커스터머": "customer",
                "서버": "server",
                "트랜잭션": "transaction",
            },
            provider=provider,
        )

        results = await mapper.rewrite_many(
            text for text in ("서버 상태", "커스터머 조회", "트랜잭션 로그")
        )

        self.assertIsInstance(results, tuple)
        self.assertEqual(
            [result.rewritten_text for result in results],
            ["server 상태", "customer 조회", "transaction 로그"],
        )
        self.assertEqual(provider.call_count, 0)

    async def test_rewrite_many_bounds_provider_concurrency(self):
        provider = BlockingKeepProvider()
        mapper = AgenticPronunciationMapper(["transaction"], provider=provider)

        task = asyncio.create_task(
            mapper.rewrite_many(["트랜잭숑"] * 5, max_concurrency=2)
        )
        await asyncio.wait_for(provider.two_active.wait(), timeout=1)

        self.assertEqual(provider.call_count, 2)
        self.assertEqual(provider.active, 2)
        self.assertFalse(task.done())

        provider.release.set()
        results = await asyncio.wait_for(task, timeout=1)

        self.assertEqual(len(results), 5)
        self.assertEqual(provider.call_count, 5)
        self.assertEqual(provider.max_active, 2)

    async def test_rewrite_many_accepts_an_empty_iterable(self):
        provider = CountingProvider()
        mapper = AgenticPronunciationMapper(["customer"], provider=provider)

        self.assertEqual(await mapper.rewrite_many(iter(())), ())
        self.assertEqual(provider.call_count, 0)

    async def test_rewrite_many_cancels_and_drains_siblings_on_unexpected_error(self):
        provider = FailingAndBlockingProvider()
        mapper = AgenticPronunciationMapper(["transaction"], provider=provider)

        with self.assertRaisesRegex(RuntimeError, "contract bug"):
            await asyncio.wait_for(
                mapper.rewrite_many(
                    ["트랜잭숑", "트랜잭숀", "트랜잭숀"],
                    max_concurrency=2,
                ),
                timeout=1,
            )

        self.assertTrue(provider.blocking_cancelled.is_set())

    async def test_rewrite_many_validates_batch_arguments(self):
        mapper = AgenticPronunciationMapper(
            ["customer"],
            custom_mappings={"커스터머": "customer"},
            provider=CountingProvider(),
        )

        for value in ("커스터머", b"customer", None, 42):
            with self.subTest(texts=value):
                with self.assertRaises(TypeError):
                    await mapper.rewrite_many(value)

        with self.assertRaises(TypeError):
            await mapper.rewrite_many(["커스터머", 42])

        for value in (0, -1, True, 1.5):
            with self.subTest(max_concurrency=value):
                with self.assertRaises(ValueError):
                    await mapper.rewrite_many([], max_concurrency=value)

        for value in (0, -1, True, 1.5):
            with self.subTest(max_batch_size=value):
                with self.assertRaises(ValueError):
                    await mapper.rewrite_many([], max_batch_size=value)

        with self.assertRaisesRegex(ValueError, "max_batch_size=2"):
            await mapper.rewrite_many(
                (value for value in ("one", "two", "three")),
                max_batch_size=2,
            )

    async def test_map_sentences_refuses_a_running_event_loop(self):
        mapper = AgenticPronunciationMapper(
            ["customer"],
            custom_mappings={"커스터머": "customer"},
            provider=CountingProvider(),
        )

        with self.assertRaisesRegex(RuntimeError, "await rewrite_many"):
            mapper.map_sentences(["커스터머"])


class TestAgenticPronunciationMapperSyncBatch(unittest.TestCase):
    def test_map_sentences_returns_rewritten_strings_in_order(self):
        mapper = AgenticPronunciationMapper(
            ["customer", "server"],
            custom_mappings={"커스터머": "customer", "서버": "server"},
            provider=CountingProvider(),
        )

        self.assertEqual(
            mapper.map_sentences(("커스터머 조회", "서버 상태")),
            ["customer 조회", "server 상태"],
        )


if __name__ == "__main__":
    unittest.main()
