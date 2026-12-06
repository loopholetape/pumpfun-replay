#!/usr/bin/env python3
"""replay_client.py: a small client for the replay for pump.fun bots at https://replay.loopholetape.com/.

It compares a wallet’s latest eligible buy for free with "try WALLET", and "buy --wallet WALLET" downloads the
wallet’s picks and buys their replay over x402, or sends the wallet in one request when a pass pays. Give --up and --down as percentages and --seconds as the time limit, or give
--seconds alone for a fixed holding time. It also checks a picks file, samples its first buy and recovers paid runs.
Any wallet that holds the USDC can pay, and that wallet signs to fetch the answer again. To buy over x402,
the service answers a request that
carries no payment with status 402 and its terms, this script signs one USDC transfer for exactly the price the terms
name, and sends the request again with that signed transfer in a header. The service that settles the payment pays the
network fee, so the wallet needs USDC and no SOL.

For buy and results you can give a data pass with --key or LOOPHOLE_PASS, and the client sends the key to the
replay in the X-Api-Key header. When you use a signing wallet, the client reads the keypair file you name and signs
one transfer or one line of text for recovery, and the signing key stays on your machine. It talks to two addresses only: the replay
service and a Solana RPC node, which it asks for a recent blockhash. Read it before you give it a key, as you should
with any script that asks for one, and use a wallet that holds little.

  python replay_client.py try     WALLET [--up 30 --down 20 --seconds 60]
  python replay_client.py buy     --wallet WALLET --keypair your-keypair.json
  python replay_client.py check   picks.json
  python replay_client.py sample  picks.json
  python replay_client.py buy     picks.json --keypair your-keypair.json [--max-usdc 1] [--rpc URL] [--out answer.json]
  python replay_client.py results --keypair your-keypair.json

It needs Python 3.9 or newer and one package: pip install solders
"""
import argparse
from decimal import Decimal, InvalidOperation
from pathlib import Path
import base64
import json
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

SERVICE = 'https://replay.loopholetape.com/'
PAY_TO = '9HkwyUhDMyjbpSpnyu5xuZ9vRaFQeajnJsavhie7XcsT'          # the address the service is paid at; a run is never paid to another one unless you say so
USDC = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'
SOLANA_MAINNET = 'solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp'
RPC = 'https://api.mainnet-beta.solana.com'


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def spending_limit(value):
    try:
        amount = Decimal(value)
        if amount.is_finite() and amount >= 0:
            return amount
    except InvalidOperation:
        pass
    raise argparse.ArgumentTypeError("Give a finite spending limit of zero or more USDC.")


def fetch(req, timeout=120):
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def post(url, body, headers=None, timeout=120):
    headers = {'Content-Type': 'application/json', 'User-Agent': 'replay-client/0.1', **(headers or {})}
    return fetch(urllib.request.Request(url, data=body, headers=headers), timeout)


def header(headers, name):
    return next((v for k, v in headers.items() if k.lower() == name), None)


def said(raw):
    try:
        doc = json.loads(raw)
        return doc if isinstance(doc, dict) else {}
    except ValueError:
        return {}


def keypair(path):
    from solders.keypair import Keypair
    return Keypair.from_bytes(bytes(json.loads(Path(path).expanduser().read_bytes())))


def recent_blockhash(rpc):
    body = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'getLatestBlockhash', 'params': [{'commitment': 'confirmed'}]}).encode()
    st, _, raw = post(rpc, body, timeout=30)
    return json.loads(raw)['result']['value']['blockhash']


def signed_payment(kp, terms, accept, blockhash):
    """The header PAYMENT-SIGNATURE: one USDC transfer of exactly the named amount, signed by the wallet and left for the
    service's fee payer to sign and send."""
    from solders.hash import Hash
    from solders.instruction import AccountMeta, Instruction
    from solders.message import MessageV0, to_bytes_versioned
    from solders.pubkey import Pubkey
    from solders.signature import Signature
    from solders.transaction import VersionedTransaction
    token = Pubkey.from_string('TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA')
    ata_program = Pubkey.from_string('ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL')
    budget = Pubkey.from_string('ComputeBudget111111111111111111111111111111')
    memo = Pubkey.from_string('MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr')
    mint, pay_to, fee_payer = Pubkey.from_string(accept['asset']), Pubkey.from_string(accept['payTo']), Pubkey.from_string(accept['extra']['feePayer'])
    payer = kp.pubkey()

    def account(owner):
        return Pubkey.find_program_address([bytes(owner), bytes(token), bytes(mint)], ata_program)[0]
    instructions = [
        Instruction(budget, bytes([2]) + struct.pack('<I', 20_000), []),
        Instruction(budget, bytes([3]) + struct.pack('<Q', 1), []),
        Instruction(token, bytes([12]) + struct.pack('<Q', int(accept['amount'])) + bytes([6]), [
            AccountMeta(account(payer), False, True), AccountMeta(mint, False, False),
            AccountMeta(account(pay_to), False, True), AccountMeta(payer, True, False)]),
        Instruction(memo, os.urandom(16).hex().encode(), []),
    ]
    message = MessageV0.try_compile(fee_payer, instructions, [], Hash.from_string(blockhash))
    signers = list(message.account_keys)[:message.header.num_required_signatures]
    if signers != [fee_payer, payer]:
        sys.exit('The transfer did not come out with the two signers it should have, so nothing was signed.')
    tx = VersionedTransaction.populate(message, [Signature.default(), kp.sign_message(to_bytes_versioned(message))])
    payload = {'x402Version': 2, 'resource': terms.get('resource'), 'accepted': accept, 'payload': {'transaction': base64.b64encode(bytes(tx)).decode()}}
    if terms.get('extensions'):
        payload['extensions'] = terms['extensions']
    return base64.b64encode(json.dumps(payload, separators=(',', ':')).encode()).decode()


def show(out):
    if out.get('explanation'):
        print(out['explanation'])
        print()
    for x in out.get('results') or []:
        paper = (x.get('paper') or {}).get('net_sol')
        print('%-24s %-22s replayed %s SOL%s' % (str(x.get('id'))[:24], x.get('status'), x.get('net_sol'), (' | on paper %s SOL' % paper[:14]) if paper else ''))
    for key in ('sample', 'kept', 'message'):
        if out.get(key):
            print(out[key])


def main():
    ap = argparse.ArgumentParser(description='Client for the replay for pump.fun bots.')
    ap.add_argument('command', choices=['try', 'check', 'sample', 'buy', 'results'])
    ap.add_argument('picks', nargs='?', help='a wallet address for try or a JSON picks file for check, sample or buy')
    ap.add_argument('--block0', action='store_true', help='Show a taxed buy in the free try or give taxed buys the first places in a wallet run paid with a pass.')
    ap.add_argument('--wallet', help='buy the picks from this public wallet address')
    ap.add_argument('--up', help='sell after this percentage rise')
    ap.add_argument('--down', help='sell after this percentage fall')
    ap.add_argument('--seconds', type=int, help='sell after this many seconds, or earlier if a percentage is reached')
    ap.add_argument('--delay-ms', type=int, help='allow this many milliseconds for the entry order to land')
    ap.add_argument('--key', help='Use a data pass to buy a run or read its saved answers.')
    ap.add_argument('--keypair', help='the wallet that pays: a Solana keypair file (a JSON list of 64 numbers)')
    ap.add_argument('--max-usdc', type=spending_limit, default=Decimal(1), help='never sign a payment above this (default 1)')
    ap.add_argument('--service', default=SERVICE)
    ap.add_argument('--pay-to', default=PAY_TO, help='the only address a payment may go to')
    ap.add_argument('--rpc', default=RPC, help='a Solana RPC node, asked for a recent blockhash and nothing else')
    ap.add_argument('--out', help='write the full answer to this file')
    a = ap.parse_args()
    if a.key is not None and a.command not in ('buy', 'results'):
        ap.error('Use a data pass with the buy or results command.')
    pass_key = a.key if a.key is not None else os.getenv('LOOPHOLE_PASS')
    pass_headers = {'X-Api-Key': pass_key} if pass_key else {}
    base = a.service.rstrip('/') + '/'

    wallet = a.picks if a.command == 'try' else a.wallet
    if a.wallet and (a.command != 'buy' or a.picks):
        ap.error('Use buy with either a picks file or --wallet.')
    if a.command == 'try' and not wallet:
        ap.error('Give the public wallet address after try.')
    options = {}
    if a.up is not None or a.down is not None:
        rule = dict(type='threshold', up_bps=3000, down_bps=2000, max_seconds=60 if a.seconds is None else a.seconds)
        for key, value in (('up_bps', a.up), ('down_bps', a.down)):
            if value is not None:
                if not re.fullmatch(r'(?:[0-9]{1,17}(?:\.[0-9]{0,2})?|\.[0-9]{1,2})', value):
                    ap.error('Give each percentage as a number with up to two decimal places.')
                rule[key] = int(Decimal(value) * 100)
        options['exit'] = rule
    elif a.seconds is not None:
        options['exit'] = dict(type='time', seconds=a.seconds)
    if a.block0:
        if a.command != 'try' and not (a.command == 'buy' and a.wallet and pass_key):
            ap.error('Use --block0 with a free try or a wallet run paid with a data pass.')
        options['block0'] = True
    if a.delay_ms is not None:
        options['delay_ms'] = a.delay_ms
    if options and not wallet:
        ap.error('Use the exit and delay options with a wallet address.')
    if a.command == 'try':
        st, _, raw = post(base + 'v1/try', json.dumps(dict(wallet=wallet, **options)).encode())
        out = said(raw)
        if st != 200 or not out.get('comparison'):
            sys.exit(out.get('message') or 'The service could not compare this wallet.')
        print(out['comparison']['message'])
        if a.out:
            Path(a.out).write_bytes(raw)
        return

    if a.command in ('buy', 'results') and not (pass_key or a.keypair):
        ap.error('Give a data pass with --key or LOOPHOLE_PASS, or use --keypair for the wallet that pays over x402.')
    if a.command == 'results':
        query = {}
        if not pass_key:
            kp = keypair(a.keypair)
            line = 'replay results payer=%s date=%s' % (kp.pubkey(), time.strftime('%Y-%m-%d', time.gmtime()))
            query = {'payer': str(kp.pubkey()), 'signature': str(kp.sign_message(line.encode()))}
        runs = []
        pending = needs_review = 0
        while True:
            st, _, raw = post(base + 'v1/replay/results', json.dumps(query).encode(), pass_headers)
            out = said(raw)
            print(out.get('message') or 'The wallet did not receive a readable answer.')
            if st != 200 or out.get('ok') is not True:
                sys.exit(1)
            pending += out.get('pending', 0)
            needs_review += out.get('needs_review', 0)
            for run in out.get('runs') or []:
                if not pass_key:
                    print('This run was paid with transaction %s.' % run.get('transaction'))
                show(run.get('answer') or {})
                runs.append(run)
            if not out.get('next_cursor'):
                break
            query['cursor'] = out['next_cursor']
        out.update(runs=runs, pending=pending, needs_review=needs_review)
        if pending or needs_review:
            out['message'] = 'Some orders still need a check, so review the counts before paying again.'
        if a.out:
            Path(a.out).write_text(json.dumps(out, indent=1))
        return

    if wallet and pass_key:
        body = json.dumps(dict(wallet=wallet, **options)).encode()
    elif wallet:
        query = dict(wallet=wallet, **options)
        if 'exit' in query:
            query['exit'] = json.dumps(query['exit'], separators=(',', ':'))
        st, _, body = fetch(urllib.request.Request(base + 'try/document.json?' + urlencode(query),
                                                  headers={'User-Agent': 'replay-client/0.1'}))
        if st != 200 or not said(body).get('picks'):
            sys.exit(said(body).get('message') or 'The service could not supply a picks document.')
    elif a.picks:
        body = Path(a.picks).read_bytes()
    else:
        ap.error('%s needs a picks document.' % a.command)
    if a.command in ('check', 'sample'):
        st, _, raw = post(base + ('v1/check' if a.command == 'check' else 'v1/replay/first'), body)
        out = said(raw)
        print('status %d' % st)
        show(out)
        if a.out:
            Path(a.out).write_text(json.dumps(out, indent=1))
        if st != 200 or not out:
            sys.exit(1)
        return

    if pass_key:
        st, _, raw = post(base + 'v1/replay', body, pass_headers)
        out = said(raw)
        show(out)
        if a.out:
            Path(a.out).write_bytes(raw)
        if st != 200 or not isinstance(out.get('results'), list):
            sys.exit(1)
        return

    url = base + 'v1/replay'
    st, headers, raw = post(url, body)
    if st != 402:
        print('The service did not ask for a payment (status %d), so nothing was signed.' % st)
        show(said(raw))
        sys.exit(1)
    terms = json.loads(base64.b64decode(header(headers, 'payment-required')))
    accept = next((x for x in terms.get('accepts', []) if x.get('scheme') == 'exact' and x.get('network') == SOLANA_MAINNET and x.get('asset') == USDC), None)
    if accept is None:
        sys.exit('The terms offer no plain USDC payment on Solana, so nothing was signed.')
    if not isinstance(accept.get('amount'), str) or not accept['amount'].isascii() or not accept['amount'].isdigit() or not 0 < int(accept['amount']) < 2**64:
        sys.exit('The offer needs a positive whole amount in the smallest units of USDC.')
    price = Decimal(accept['amount']) / Decimal(1_000_000)
    print('The service asks for %.2f USDC, paid to %s.' % (price, accept['payTo']))
    if accept['payTo'] != a.pay_to:
        sys.exit('That is not the address this client pays (%s), so nothing was signed.' % a.pay_to)
    if price > a.max_usdc:
        sys.exit('That is more than --max-usdc allows (%.2f), so nothing was signed.' % a.max_usdc)
    kp = keypair(a.keypair)
    signature = signed_payment(kp, terms, accept, recent_blockhash(a.rpc))
    recovery = 'Check the transfer in your wallet and run results with the same keypair before paying again.'
    try:
        st, headers, raw = post(url, body, {'PAYMENT-SIGNATURE': signature})
    except (OSError, TimeoutError):
        print('The signed request did not receive a reply. ' + recovery)
        sys.exit(1)
    out = said(raw)
    receipt = header(headers, 'payment-response')
    try:
        receipt = json.loads(base64.b64decode(receipt)) if receipt else {}
    except (ValueError, TypeError):
        receipt = {}
    print('status %d' % st)
    if isinstance(receipt, dict) and receipt.get('success'):
        print('The payment settled in transaction %s.' % receipt.get('transaction'))
    if st == 200:
        show(out)
    elif st == 402:
        print('The payment was not confirmed to this client. If the transfer left your wallet all the same, the answer is kept: wait a minute and run "results" with the same keypair.')
    else:
        show(out)
        print(recovery)
    if a.out and out:
        Path(a.out).write_text(json.dumps(out, indent=1))
    if st != 200 or not isinstance(out.get('results'), list):
        sys.exit(1)


if __name__ == '__main__':
    main()
