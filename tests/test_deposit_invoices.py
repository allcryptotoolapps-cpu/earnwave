import asyncio
import os
import socket
import time
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("BOT_TOKEN", "123456789:AAFakeTokenForLocalEarnWaveTesting000")
os.environ.setdefault("DATABASE_URL", "postgresql://earnwave:earnwave@127.0.0.1:5432/earnwave")

TRON_ADDRESS = "TXYZopqrsEFGHJKLMNPQRSTUVWxy123456"
BEP_ADDRESS = "0x1111111111111111111111111111111111111111"


def postgres_port_open():
    try:
        sock = socket.create_connection(("127.0.0.1", 5432), 1)
    except OSError:
        return False
    sock.close()
    return True


def load_main():
    """CI compiles the app but does not install aiohttp. Skip instead of erroring."""
    try:
        import main
    except ModuleNotFoundError as exc:
        raise unittest.SkipTest(f"{exc.name} is not installed") from exc
    return main


class DepositLookupTests(unittest.TestCase):
    def test_trc20_lookup_is_by_transaction_id_and_the_attribution_note_is_documented(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("/v1/transactions/", source)
        self.assertNotIn("transactions/trc20", source)
        self.assertIn("does not prove who controls the sending wallet", source)
        readme = (ROOT / "README.txt").read_text(encoding="utf-8")
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("does not prove who controls the sending wallet", readme)
        self.assertIn("does not prove who controls the sending wallet", html)
        self.assertIn("Send exactly", html)

    def test_trc20_success_comes_from_the_transaction_fixture_not_an_account_scan(self):
        main = load_main()
        events = {"data": [{
            "event_name": "Transfer",
            "contract_address": main.TRON_USDT_CONTRACT,
            "block_timestamp": 1700000000000,
            "result": {"from": "TFromAddressxxxxxxxxxxxxxxxxxxxxx", "to": TRON_ADDRESS, "value": "10004183"},
        }]}
        info = {"blockNumber": 99, "blockTimeStamp": 1700000000000, "receipt": {"result": "SUCCESS"}}
        found = main.parse_trc20_lookup(events, info, TRON_ADDRESS)
        self.assertTrue(found["ok"])
        self.assertEqual(found["value_raw"], 10004183)
        self.assertEqual(found["sender"], "TFromAddressxxxxxxxxxxxxxxxxxxxxx")
        failed = dict(info)
        failed["receipt"] = {"result": "FAILED"}
        self.assertFalse(main.parse_trc20_lookup(events, failed, TRON_ADDRESS)["ok"])
        wrong_contract = {"data": [{
            "event_name": "Transfer",
            "contract_address": "TWrongContractxxxxxxxxxxxxxxxxxxx",
            "result": {"to": TRON_ADDRESS, "value": "10004183"},
        }]}
        self.assertFalse(main.parse_trc20_lookup(wrong_contract, info, TRON_ADDRESS)["ok"])

    def test_bep20_still_requires_success_recipient_contract_and_twelve_confirmations(self):
        main = load_main()
        receipt = {
            "status": "0x1",
            "blockNumber": "0x10",
            "logs": [{
                "address": main.BSC_USDT_CONTRACT,
                "topics": [
                    main.TRANSFER_TOPIC,
                    "0x" + "ab" * 32,
                    "0x" + "00" * 12 + BEP_ADDRESS[2:].lower(),
                ],
                "data": hex(10 * 10 ** 18),
            }],
        }
        short = main.parse_bep20_lookup(receipt, "0x14", BEP_ADDRESS, hex(1_700_000_000))
        self.assertFalse(short["ok"])
        ready = main.parse_bep20_lookup(receipt, "0x1b", BEP_ADDRESS, hex(1_700_000_000))
        self.assertTrue(ready["ok"])
        self.assertGreaterEqual(ready["confirmations"], 12)
        wrong = dict(receipt)
        wrong["logs"] = [{
            "address": "0x0000000000000000000000000000000000000001",
            "topics": receipt["logs"][0]["topics"],
            "data": receipt["logs"][0]["data"],
        }]
        self.assertFalse(main.parse_bep20_lookup(wrong, "0x1b", BEP_ADDRESS, hex(1_700_000_000))["ok"])
        failed = dict(receipt)
        failed["status"] = "0x0"
        self.assertFalse(main.parse_bep20_lookup(failed, "0x1b", BEP_ADDRESS, hex(1_700_000_000))["ok"])


@unittest.skipUnless(postgres_port_open(), "PostgreSQL is not running on localhost")
class DepositInvoiceBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main as core
        cls.core = core
        cls.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(cls.loop)
        cls.loop.run_until_complete(core.setup_database())
        cls.loop.run_until_complete(cls._settings())

    @classmethod
    async def _settings(cls):
        await cls.core.set_setting("deposit_address_TRC20", TRON_ADDRESS)
        await cls.core.set_setting("deposit_address_BEP20", BEP_ADDRESS)

    @classmethod
    def tearDownClass(cls):
        cls.loop.run_until_complete(cls.core.db_pool.close())
        cls.loop.close()

    def setUp(self):
        self.users = []
        self.txids = []
        self._lookup = self.core.lookup_usdt_transfer
        self._fetch = self.core.fetch_usdt_transfer

    def tearDown(self):
        self.core.lookup_usdt_transfer = self._lookup
        self.core.fetch_usdt_transfer = self._fetch
        self.core.secrets.randbelow = __import__("secrets").randbelow
        self.loop.run_until_complete(self._cleanup())

    def run_async(self, coro):
        return self.loop.run_until_complete(coro)

    async def _cleanup(self):
        async with self.core.db_pool.acquire() as conn:
            if self.txids:
                await conn.execute("DELETE FROM deposit_txid_registry WHERE txid = ANY($1::text[])", self.txids)
                await conn.execute("DELETE FROM unmatched_deposits WHERE LOWER(txid) = ANY($1::text[])", self.txids)
                await conn.execute(
                    "DELETE FROM advertiser_transactions WHERE LOWER(reference) = ANY($1::text[])", self.txids)
            if self.users:
                await conn.execute("DELETE FROM admin_audit_log WHERE admin_id = ANY($1::bigint[]) OR detail::text LIKE ANY($2::text[])", self.users, [f"%{uid}%" for uid in self.users])
                await conn.execute("DELETE FROM deposit_invoices WHERE user_id = ANY($1::bigint[])", self.users)
                await conn.execute("DELETE FROM advertiser_wallets WHERE user_id = ANY($1::bigint[])", self.users)
                await conn.execute("DELETE FROM users WHERE user_id = ANY($1::bigint[])", self.users)

    def track(self, *ids):
        self.users.extend(ids)

    def remember(self, txid):
        self.txids.append(self.core.normalize_txid(txid))

    async def add_user(self, uid):
        self.track(uid)
        async with self.core.db_pool.acquire() as conn:
            await conn.execute("INSERT INTO users(user_id, points) VALUES($1,0) ON CONFLICT DO NOTHING", uid)
            await conn.execute("INSERT INTO advertiser_wallets(user_id) VALUES($1) ON CONFLICT DO NOTHING", uid)

    def uid(self, slot):
        return int(time.time() * 1000) % 1_000_000_000_000 + 760_000_000_000 + slot

    def patch_lookup(self, found):
        async def fake(network, txid):
            payload = dict(found)
            payload["network"] = network
            payload.setdefault("recipient", TRON_ADDRESS if network == "TRC20" else BEP_ADDRESS)
            return payload
        self.core.fetch_usdt_transfer = fake

    def test_active_amounts_are_globally_unique_and_retry_on_conflict(self):
        first, second = self.uid(1), self.uid(2)

        async def run():
            await self.add_user(first)
            await self.add_user(second)
            original = self.core.secrets.randbelow
            self.core.secrets.randbelow = lambda _limit: 0
            try:
                one = await self.core.create_deposit_invoice(first, "TRC20", "10")
                try:
                    await self.core.create_deposit_invoice(second, "TRC20", "10")
                    collided = False
                except RuntimeError as exc:
                    collided = "unique amount" in str(exc)
            finally:
                self.core.secrets.randbelow = original
            other = await self.core.create_deposit_invoice(second, "TRC20", "10")
            return one["exact_amount"], other["exact_amount"], collided

        left, right, collided = self.run_async(run())
        self.assertTrue(collided)
        self.assertNotEqual(left, right)

    def test_submitting_someone_elses_hash_does_not_credit_the_submitter(self):
        owner, other, admin = self.uid(3), self.uid(4), self.uid(5)
        txid = "11" * 32
        self.remember(txid)

        async def run():
            await self.add_user(owner)
            await self.add_user(other)
            await self.add_user(admin)
            invoice = await self.core.create_deposit_invoice(owner, "TRC20", "25")
            when = datetime.now(timezone.utc)
            self.patch_lookup({
                "ok": True,
                "sender": "TSomeoneElsesWalletxxxxxxxxxxxx",
                "value_raw": int(invoice["exact_amount"] * Decimal(10 ** 6)),
                "chain_timestamp": when,
            })
            recorded = await self.core.classify_and_record_deposit("TRC20", txid, other)
            approved = await self.core.approve_pending_deposit(admin, recorded["proof_id"])
            again = await self.core.approve_pending_deposit(admin, recorded["proof_id"])
            async with self.core.db_pool.acquire() as conn:
                owner_balance = await conn.fetchval("SELECT available FROM advertiser_wallets WHERE user_id=$1", owner)
                other_balance = await conn.fetchval("SELECT available FROM advertiser_wallets WHERE user_id=$1", other)
                audits = await conn.fetchval(
                    "SELECT COUNT(*) FROM admin_audit_log WHERE action='deposit_credit' AND target_id=$1",
                    str(recorded["proof_id"]),
                )
            return recorded, approved, again, owner_balance, other_balance, audits

        recorded, approved, again, owner_balance, other_balance, audits = self.run_async(run())
        self.assertEqual(recorded["user_id"], owner)
        self.assertEqual(recorded["status"], "submitted")
        self.assertTrue(approved["ok"])
        self.assertFalse(again["ok"])
        self.assertEqual(owner_balance, Decimal(recorded["exact_amount"]))
        self.assertEqual(other_balance, Decimal("0"))
        self.assertEqual(audits, 1)

    def test_expired_invoice_is_kept_for_review_and_credited_once(self):
        owner, admin = self.uid(6), self.uid(7)
        txid = "22" * 32
        self.remember(txid)

        async def run():
            await self.add_user(owner)
            await self.add_user(admin)
            invoice = await self.core.create_deposit_invoice(owner, "TRC20", "8")
            async with self.core.db_pool.acquire() as conn:
                await conn.execute(
                    """UPDATE deposit_invoices
                       SET created_at=NOW()-INTERVAL '2 hours',
                           expires_at=NOW()-INTERVAL '1 hour',
                           grace_until=NOW()+INTERVAL '6 days'
                       WHERE invoice_id=$1""",
                    invoice["invoice_id"],
                )
            paid_at = datetime.now(timezone.utc) - timedelta(minutes=90)
            self.patch_lookup({
                "ok": True,
                "sender": "TLatePayerxxxxxxxxxxxxxxxxxxxxxx",
                "value_raw": int(invoice["exact_amount"] * Decimal(10 ** 6)),
                "chain_timestamp": paid_at,
            })
            recorded = await self.core.classify_and_record_deposit("TRC20", txid, owner)
            async with self.core.db_pool.acquire() as conn:
                reusable = await self.core.create_deposit_invoice(owner, "TRC20", "8")
                held = reusable["exact_amount"] == invoice["exact_amount"]
            credited = await self.core.credit_late_deposit(admin, recorded["record_id"])
            repeated = await self.core.credit_late_deposit(admin, recorded["record_id"])
            async with self.core.db_pool.acquire() as conn:
                balance = await conn.fetchval("SELECT available FROM advertiser_wallets WHERE user_id=$1", owner)
            return recorded, held, credited, repeated, balance

        recorded, held, credited, repeated, balance = self.run_async(run())
        self.assertEqual(recorded["status"], "late_review")
        self.assertFalse(held)
        self.assertTrue(credited["ok"])
        self.assertFalse(repeated["ok"])
        self.assertEqual(balance, Decimal(recorded["exact_amount"]))

    def test_old_chain_time_does_not_attach_to_a_newer_invoice(self):
        owner = self.uid(8)
        txid = "33" * 32
        self.remember(txid)

        async def run():
            await self.add_user(owner)
            invoice = await self.core.create_deposit_invoice(owner, "TRC20", "4")
            self.patch_lookup({
                "ok": True,
                "sender": "TOldPaymentxxxxxxxxxxxxxxxxxxxxx",
                "value_raw": int(invoice["exact_amount"] * Decimal(10 ** 6)),
                "chain_timestamp": datetime.now(timezone.utc) - timedelta(days=10),
            })
            recorded = await self.core.classify_and_record_deposit("TRC20", txid, owner)
            async with self.core.db_pool.acquire() as conn:
                balance = await conn.fetchval("SELECT available FROM advertiser_wallets WHERE user_id=$1", owner)
            return recorded, balance

        recorded, balance = self.run_async(run())
        self.assertEqual(recorded["status"], "unmatched")
        self.assertEqual(balance, Decimal("0"))

    def test_duplicate_txid_is_rejected_for_old_proofs_and_new_records(self):
        owner = self.uid(9)
        old_txid = "44" * 32
        new_txid = "55" * 32
        self.remember(old_txid)
        self.remember(new_txid)

        async def run():
            await self.add_user(owner)
            async with self.core.db_pool.acquire() as conn:
                proof_id = await conn.fetchval(
                    """INSERT INTO advertiser_transactions(user_id, tx_type, amount, network, reference, note)
                       VALUES($1,'deposit',1,'TRC20',$2,'historical proof') RETURNING tx_id""",
                    owner, old_txid,
                )
                await self.core.backfill_deposit_txid_registry(conn)
            self.patch_lookup({
                "ok": True, "sender": "THistoricalxxxxxxxxxxxxxxxxxxxx",
                "value_raw": 1_000_000, "chain_timestamp": datetime.now(timezone.utc),
            })
            duplicate = await self.core.classify_and_record_deposit("TRC20", old_txid, owner)
            invoice = await self.core.create_deposit_invoice(owner, "TRC20", "3")
            self.patch_lookup({
                "ok": True, "sender": "TNewxxxxxxxxxxxxxxxxxxxxxxxxxxx",
                "value_raw": int(invoice["exact_amount"] * Decimal(10 ** 6)),
                "chain_timestamp": datetime.now(timezone.utc),
            })
            first = await self.core.classify_and_record_deposit("TRC20", new_txid, owner)
            second = await self.core.classify_and_record_deposit("TRC20", new_txid, owner)
            return duplicate, first, second, proof_id

        duplicate, first, second, _proof_id = self.run_async(run())
        self.assertEqual(duplicate["status"], "duplicate")
        self.assertEqual(first["status"], "submitted")
        self.assertEqual(second["status"], "duplicate")

    def test_old_proof_without_an_invoice_keeps_the_previous_amount_check(self):
        owner, admin = self.uid(10), self.uid(11)
        txid = "66" * 32
        self.remember(txid)

        async def run():
            await self.add_user(owner)
            await self.add_user(admin)
            async with self.core.db_pool.acquire() as conn:
                proof_id = await conn.fetchval(
                    """INSERT INTO advertiser_transactions(user_id, tx_type, amount, network, reference, note)
                       VALUES($1,'deposit',1.00000099,'TRC20',$2,'old proof') RETURNING tx_id""",
                    owner, txid,
                )
                await self.core.backfill_deposit_txid_registry(conn)
            self.patch_lookup({
                "ok": True, "sender": "TOldRulexxxxxxxxxxxxxxxxxxxxxxx",
                "value_raw": 1_000_000, "chain_timestamp": datetime.now(timezone.utc),
            })
            approved = await self.core.approve_pending_deposit(admin, proof_id)
            async with self.core.db_pool.acquire() as conn:
                balance = await conn.fetchval("SELECT available FROM advertiser_wallets WHERE user_id=$1", owner)
            return approved, balance

        approved, balance = self.run_async(run())
        self.assertTrue(approved["ok"])
        self.assertEqual(balance, Decimal("1.00000099"))

    def test_concurrent_approvals_credit_once(self):
        owner, admin = self.uid(12), self.uid(13)
        txid = "77" * 32
        self.remember(txid)

        async def run():
            await self.add_user(owner)
            await self.add_user(admin)
            invoice = await self.core.create_deposit_invoice(owner, "BEP20", "12")
            self.patch_lookup({
                "ok": True, "sender": "0x" + "ab" * 20,
                "value_raw": int(invoice["exact_amount"] * Decimal(10 ** 18)),
                "chain_timestamp": datetime.now(timezone.utc),
                "confirmations": 12,
            })
            recorded = await self.core.classify_and_record_deposit("BEP20", txid, owner)
            results = await asyncio.gather(
                self.core.approve_pending_deposit(admin, recorded["proof_id"]),
                self.core.approve_pending_deposit(admin, recorded["proof_id"]),
            )
            async with self.core.db_pool.acquire() as conn:
                balance = await conn.fetchval("SELECT available FROM advertiser_wallets WHERE user_id=$1", owner)
            return results, balance, invoice["exact_amount"]

        results, balance, exact = self.run_async(run())
        self.assertEqual(sum(1 for item in results if item.get("ok")), 1)
        self.assertEqual(balance, exact)

    def test_wrong_contract_recipient_amount_and_short_confirmations_fail(self):
        main = self.core
        wrong_recipient = main.parse_trc20_lookup(
            {"data": [{"event_name": "Transfer", "contract_address": main.TRON_USDT_CONTRACT,
                       "result": {"to": "TNotTheDepositAddressxxxxxxxxxx", "value": "1"}}]},
            {"blockNumber": 1, "receipt": {"result": "SUCCESS"}},
            TRON_ADDRESS,
        )
        self.assertFalse(wrong_recipient["ok"])
        short = main.parse_bep20_lookup(
            {"status": "0x1", "blockNumber": "0x10", "logs": [{
                "address": main.BSC_USDT_CONTRACT,
                "topics": [main.TRANSFER_TOPIC, "0x" + "11" * 32, "0x" + "00" * 12 + BEP_ADDRESS[2:]],
                "data": hex(5 * 10 ** 18),
            }]},
            "0x11", BEP_ADDRESS, hex(1_700_000_000),
        )
        self.assertFalse(short["ok"])
        self.assertNotEqual(
            main.raw_value_for_amount("TRC20", Decimal("10.004183")),
            main.raw_value_for_amount("TRC20", Decimal("10")),
        )

    def test_payment_inside_the_grace_window_matches_after_the_invoice_is_closed(self):
        owner, admin, stranger = self.uid(20), self.uid(21), self.uid(22)
        txid = "88" * 32
        self.remember(txid)

        async def run():
            await self.add_user(owner)
            await self.add_user(admin)
            await self.add_user(stranger)
            invoice = await self.core.create_deposit_invoice(owner, "TRC20", "6")
            paid_at = datetime.now(timezone.utc) - timedelta(days=3)
            async with self.core.db_pool.acquire() as conn:
                await conn.execute(
                    """UPDATE deposit_invoices
                       SET status='closed',
                           created_at=$2,
                           expires_at=$3,
                           grace_until=$4
                       WHERE invoice_id=$1""",
                    invoice["invoice_id"],
                    paid_at - timedelta(hours=2),
                    paid_at - timedelta(hours=1),
                    paid_at + timedelta(hours=1),
                )
            self.patch_lookup({
                "ok": True, "sender": "TLateAfterGracexxxxxxxxxxxxxxxxx",
                "value_raw": int(invoice["exact_amount"] * Decimal(10 ** 6)),
                "chain_timestamp": paid_at,
            })
            recorded = await self.core.classify_and_record_deposit("TRC20", txid, stranger)
            credited = await self.core.credit_late_deposit(admin, recorded["record_id"])
            async with self.core.db_pool.acquire() as conn:
                owner_balance = await conn.fetchval("SELECT available FROM advertiser_wallets WHERE user_id=$1", owner)
                stranger_balance = await conn.fetchval("SELECT available FROM advertiser_wallets WHERE user_id=$1", stranger)
            return recorded, credited, owner_balance, stranger_balance

        recorded, credited, owner_balance, stranger_balance = self.run_async(run())
        self.assertEqual(recorded["status"], "late_review")
        self.assertEqual(recorded["user_id"], owner)
        self.assertTrue(credited["ok"])
        self.assertEqual(credited["user_id"], owner)
        self.assertEqual(owner_balance, Decimal(recorded["exact_amount"]))
        self.assertEqual(stranger_balance, Decimal("0"))

    def test_overlapping_windows_for_one_amount_go_to_unmatched(self):
        owner = self.uid(23)
        txid = "99" * 32
        self.remember(txid)

        async def run():
            await self.add_user(owner)
            invoice = await self.core.create_deposit_invoice(owner, "TRC20", "7")
            paid_at = datetime.now(timezone.utc) - timedelta(days=2)
            start = paid_at - timedelta(hours=3)
            async with self.core.db_pool.acquire() as conn:
                await conn.execute(
                    """UPDATE deposit_invoices
                       SET status='closed', created_at=$2, expires_at=$3, grace_until=$4
                       WHERE invoice_id=$1""",
                    invoice["invoice_id"], start, paid_at - timedelta(hours=1), paid_at + timedelta(hours=2),
                )
                await conn.execute(
                    """INSERT INTO deposit_invoices(
                         user_id, network, base_amount, exact_amount, deposit_address,
                         status, created_at, expires_at, grace_until
                       ) VALUES($1,'TRC20',$2,$3,$4,'closed',$5,$6,$7)""",
                    owner, invoice["exact_amount"], invoice["exact_amount"], TRON_ADDRESS,
                    start, paid_at - timedelta(hours=1), paid_at + timedelta(hours=2),
                )
            self.patch_lookup({
                "ok": True, "sender": "TAmbiguousxxxxxxxxxxxxxxxxxxxxx",
                "value_raw": int(invoice["exact_amount"] * Decimal(10 ** 6)),
                "chain_timestamp": paid_at,
            })
            recorded = await self.core.classify_and_record_deposit("TRC20", txid, owner)
            async with self.core.db_pool.acquire() as conn:
                linked = await conn.fetchval(
                    "SELECT COUNT(*) FROM deposit_invoices WHERE txid=$1", self.core.normalize_txid(txid))
            return recorded, linked

        recorded, linked = self.run_async(run())
        self.assertEqual(recorded["status"], "unmatched")
        self.assertEqual(recorded["reason"], "ambiguous_invoice")
        self.assertEqual(linked, 0)

    def test_a_second_txid_cannot_claim_an_invoice_that_already_has_a_payment(self):
        owner = self.uid(24)
        first, second = "ab" * 32, "cd" * 32
        self.remember(first)
        self.remember(second)

        async def run():
            await self.add_user(owner)
            invoice = await self.core.create_deposit_invoice(owner, "TRC20", "9")
            when = datetime.now(timezone.utc)
            value = int(invoice["exact_amount"] * Decimal(10 ** 6))
            self.patch_lookup({
                "ok": True, "sender": "TFirstxxxxxxxxxxxxxxxxxxxxxxxxx",
                "value_raw": value, "chain_timestamp": when,
            })
            opened = await self.core.classify_and_record_deposit("TRC20", first, owner)
            extra = await self.core.classify_and_record_deposit("TRC20", second, owner)
            async with self.core.db_pool.acquire() as conn:
                stored = await conn.fetchval(
                    "SELECT txid FROM deposit_invoices WHERE invoice_id=$1", invoice["invoice_id"])
            return opened, extra, stored

        opened, extra, stored = self.run_async(run())
        self.assertEqual(opened["status"], "submitted")
        self.assertEqual(extra["status"], "unmatched")
        self.assertEqual(extra["reason"], "invoice_already_has_payment")
        self.assertEqual(stored, self.core.normalize_txid(first))

    def test_concurrent_different_txids_associate_only_one_payment(self):
        owner = self.uid(25)
        first, second = "ee" * 32, "ff" * 32
        self.remember(first)
        self.remember(second)

        async def run():
            await self.add_user(owner)
            invoice = await self.core.create_deposit_invoice(owner, "TRC20", "11")
            when = datetime.now(timezone.utc)
            value = int(invoice["exact_amount"] * Decimal(10 ** 6))
            self.patch_lookup({
                "ok": True, "sender": "TRacexxxxxxxxxxxxxxxxxxxxxxxxxx",
                "value_raw": value, "chain_timestamp": when,
            })
            results = await asyncio.gather(
                self.core.classify_and_record_deposit("TRC20", first, owner),
                self.core.classify_and_record_deposit("TRC20", second, owner),
            )
            async with self.core.db_pool.acquire() as conn:
                stored = await conn.fetchval(
                    "SELECT txid FROM deposit_invoices WHERE invoice_id=$1", invoice["invoice_id"])
                proofs = await conn.fetchval(
                    "SELECT COUNT(*) FROM advertiser_transactions WHERE invoice_id=$1", invoice["invoice_id"])
            return results, stored, proofs

        results, stored, proofs = self.run_async(run())
        associated = [item for item in results if item.get("status") == "submitted"]
        blocked = [item for item in results if item.get("reason") == "invoice_already_has_payment"]
        self.assertEqual(len(associated), 1)
        self.assertEqual(len(blocked), 1)
        self.assertEqual(proofs, 1)
        self.assertIn(stored, {self.core.normalize_txid(first), self.core.normalize_txid(second)})

    def test_verification_uses_the_address_stored_on_the_invoice(self):
        owner, admin = self.uid(26), self.uid(27)
        txid = "12" * 32
        other = "13" * 32
        self.remember(txid)
        self.remember(other)
        new_address = "TNewAddressEFGHJKLMNPQRSTUVWxy1234"

        async def run():
            await self.add_user(owner)
            await self.add_user(admin)
            await self.core.set_setting("deposit_address_TRC20", TRON_ADDRESS)
            invoice = await self.core.create_deposit_invoice(owner, "TRC20", "15")
            stored = invoice["deposit_address"]
            await self.core.set_setting("deposit_address_TRC20", new_address)
            when = datetime.now(timezone.utc)
            value = int(invoice["exact_amount"] * Decimal(10 ** 6))
            seen = []

            async def fetch(network, tx_hash):
                recipient = TRON_ADDRESS if self.core.normalize_txid(tx_hash) == self.core.normalize_txid(txid) else new_address
                return {
                    "ok": True, "network": network, "sender": "TPayerxxxxxxxxxxxxxxxxxxxxxxxxx",
                    "recipient": recipient, "value_raw": value, "chain_timestamp": when,
                }

            self.core.fetch_usdt_transfer = fetch
            original_lookup = self.core.lookup_usdt_transfer

            async def watching_lookup(network, tx_hash, deposit_address=None):
                seen.append(deposit_address)
                return await original_lookup(network, tx_hash, deposit_address)

            self.core.lookup_usdt_transfer = watching_lookup
            matched = await self.core.classify_and_record_deposit("TRC20", txid, owner)
            approved = await self.core.approve_pending_deposit(admin, matched["proof_id"])
            missed = await self.core.classify_and_record_deposit("TRC20", other, owner)
            async with self.core.db_pool.acquire() as conn:
                linked = await conn.fetchval(
                    "SELECT invoice_id FROM deposit_invoices WHERE txid=$1", self.core.normalize_txid(other))
                balance = await conn.fetchval("SELECT available FROM advertiser_wallets WHERE user_id=$1", owner)
            await self.core.set_setting("deposit_address_TRC20", TRON_ADDRESS)
            return matched, approved, missed, linked, balance, seen, stored

        matched, approved, missed, linked, balance, seen, stored = self.run_async(run())
        self.assertEqual(stored, TRON_ADDRESS)
        self.assertEqual(matched["status"], "submitted")
        self.assertTrue(approved["ok"])
        self.assertIn(TRON_ADDRESS, seen)
        self.assertNotEqual(missed.get("invoice_id"), matched["invoice_id"])
        self.assertEqual(missed["status"], "unmatched")
        self.assertIsNone(linked)
        self.assertEqual(balance, Decimal(matched["exact_amount"]))
