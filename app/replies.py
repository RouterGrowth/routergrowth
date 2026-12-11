"""Reply scoring for RouterGrowth's own app is hosted only."""


from .errors import err


def question_for(categories):
    return None


def judge(replies, categories=None):
    raise err("forbidden", "Reply scoring is not available on this server.")
