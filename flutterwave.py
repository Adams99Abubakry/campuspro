"""Minimal server-to-server client for the institution's Flutterwave v3 API."""
import base64
import hashlib
import hmac
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


class ProviderError(Exception):
    pass


class Flutterwave:
    API = 'https://api.flutterwave.com/v3'

    def __init__(self, secret):
        self.secret = secret

    def request(self, path, payload=None):
        headers = {'Authorization': f'Bearer {self.secret}', 'Accept': 'application/json'}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers['Content-Type'] = 'application/json'
        try:
            with urlopen(Request(self.API + path, data=data, headers=headers), timeout=12) as response:
                result = json.load(response)
        except (HTTPError, URLError, OSError, ValueError) as error:
            raise ProviderError('Flutterwave could not confirm this operation. Refresh its status before retrying.') from error
        if not isinstance(result, dict) or result.get('status') != 'success':
            raise ProviderError('Flutterwave did not accept the operation.')
        return result.get('data')

    def checkout(self, order, redirect_url, email):
        result = self.request('/payments', {
            'tx_ref': order['ref'], 'currency': 'NGN', 'amount': naira(order['amount']),
            'redirect_url': redirect_url, 'customer': {'email': email},
            'customizations': {'title': 'QuadTally campus payment'},
        })
        link = result.get('link', '') if isinstance(result, dict) else ''
        parsed = urlsplit(link)
        if parsed.scheme != 'https' or not parsed.hostname or not (
            parsed.hostname == 'flutterwave.com' or parsed.hostname.endswith('.flutterwave.com')
        ) or parsed.username or parsed.password:
            raise ProviderError('Flutterwave returned an invalid checkout address.')
        return link

    def transfer_account(self, order, email):
        return self.request('/virtual-account-numbers', {
            'tx_ref': order['ref'], 'email': email,
            'amount': naira(order['amount']), 'is_permanent': False,
            'narration': 'QuadTally campus payment',
        })

    def transaction(self, transaction_id):
        if not str(transaction_id).isdigit():
            raise ProviderError('Invalid payment verification identifier.')
        return self.request(f'/transactions/{transaction_id}/verify')

    def beneficiary(self, bank_code, number):
        return self.request('/accounts/resolve', {'account_bank': bank_code, 'account_number': number})

    def initiate_payout(self, payout, account, callback):
        return self.request('/transfers', {
            'account_bank': payout['bank_code'], 'account_number': account,
            'amount': naira(payout['amount']), 'currency': 'NGN', 'debit_currency': 'NGN',
            'reference': payout['id'], 'narration': 'QuadTally vendor settlement',
            'callback_url': callback,
        })

    def transfers(self, reference):
        return self.request('/transfers?' + urlencode({'reference': reference}))

    def balance(self):
        return self.request('/balances/NGN')


def naira(kobo):
    return f'{kobo // 100}.{kobo % 100:02d}'


def valid_signature(raw, supplied, secret):
    if not supplied or not secret:
        return False
    expected = base64.b64encode(hmac.new(secret.encode(), raw, hashlib.sha256).digest())
    return hmac.compare_digest(expected, supplied.encode('utf-8'))
