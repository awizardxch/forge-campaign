"""Lets the attack suites, written for claim_nfts before each message named the whole claim, run on it now."""
import hashlib

from flpcr.chain import nft_batch as nb


def consent_condition(distributor, campaign, nft, to, *others):
    return [66, 16, b"n" + nb.sha256tree([nb.TAG, distributor, campaign, to, [nft, *others]])]


def paid_condition(d, campaign, nfts, to):
    return [63, hashlib.sha256(d.reserve_full_ph + nb.claim_id(d, campaign, nfts, to)).digest()]


nb.consent_condition, nb.paid_condition = consent_condition, paid_condition
