"""Проверяемые признаки переписки. Правила ничего не записывают в карточку и не закрывают задачи."""
from __future__ import annotations

import re

from . import replies, search

_SIGN = re.compile(r"(?im)^\s*(?:--\s*$|с уважением\b|best regards\b|kind regards\b|sent from my\b)")
_INHERITED = re.compile(r"^\s*(?:re|fwd?|ответ|пересылка|отв)(?:\[\d+\])?\s*:", re.I)
_QUOTED = re.compile(r'\b(?:писал[аи]?|сообщал[аи]?|цитата|wrote|said)\s*[:,]?\s*'
                     r'(?:«[^»\n]*»|“[^”\n]*”|"[^"\n]*")', re.I)
_NEGATED = re.compile(r"\b(?:не|ни|нет|без|not|no|never|isn['’]t|wasn['’]t|don['’]t)"
                      r"(?:\s+(?:очень|совсем|так|особо|вполне|сильно|настолько|никак\w*|име\w*|"
                      r"собира\w*|планиру\w*|хоч\w*|very|at all|too|(?:plan|want|intend) to))?\s*$", re.I)
_DENIED = re.compile(r"^\s+(?:нет|не\s+(?:име\w*|было|будет|возник\w*|остал\w*|поступал\w*|требу\w*))\b", re.I)
_URGENT = re.compile(r"\b(?:срочн\w*|критич\w*|немедлен\w*|авари\w*|urgent\w*|asap|emergency|critical|"
                     r"ответ\w*\s+в течение (?:часа|\d+ минут))\b"
                     r"(?!\s+(?:вопрос|запрос|инцидент)\s+(?:снят|закрыт|реш[её]н)\b)", re.I)
_NEGATIVE = re.compile(r"\b(?:недовол\w*|разочар\w*|отврат\w*|безобраз\w*|ужасн\w*|жалоб\w*|претензи\w*|"
                       r"рекламаци\w*|возмущ\w*|disappoint\w*|angry|terrible|unhappy|complain\w*)\b", re.I)
_SATISFIED = re.compile(r"\b(?:доволен|довольн[аы]|удовлетвор[её]н[аы]?|satisfied|happy|pleased)\b", re.I)
_POSITIVE = re.compile(r"\b(?:спасибо|благодар\w*|отличн\w*|thanks?|great|excellent)\b", re.I)
_UNSOLVED = re.compile(r"\b(?:(?:проблем\w*|вопрос\w*|заявк\w*)\s+(?:(?:вс[её] ещ[её]|до сих пор|так и|пока)\s+)?"
                       r"не\s+(?:реш[её]н\w*|устран[её]н\w*|закрыт\w*)|"
                       r"(?:так и|по-прежнему|снова|вс[её] ещ[её]|до сих пор)\s+не\s+(?:работ\w*|получ\w*|реш\w*)|"
                       r"(?:still (?:not working|unresolved|waiting)|not (?:resolved|fixed)))\b", re.I)
_LEAVING = re.compile(r"\b(?:расторг(?:а\w+|н\w+|уть)\s+договор\w*|отказ(?:ыва\w+|аться|ались)\s+от\s+(?:услуг\w*|подписк\w*)|"
                      r"отмен(?:ить|ите|яем|яю)\s+(?:(?:мою|нашу)\s+)?подписку|"
                      r"(?:ухожу|уходим|перехожу|переходим)\s+к\s+(?:друг\w+|конкурент\w*)|"
                      r"(?:cancel (?:our|my) subscription|switching providers|terminate (?:our|the) contract))\b", re.I)
_INTENT = re.compile(r"\b(?P<send>отправ(?:им|лю)|перешл(?:ю|[её]м)|пришл(?:ю|[её]м)|вышл(?:ю|[её]м)|направ(?:лю|им))\b|"
                     r"\b(?P<return>верн(?:у|[её]м))\b|\b(?P<fix>исправ(?:лю|им)|устран(?:ю|им))\b|"
                     r"\b(?P<call>позвон(?:ю|им)|перезвон(?:ю|им))\b|\b(?P<pay>опла(?:чу|тим))\b|"
                     r"\b(?P<prepare>подготов(?:лю|им))\b|\b(?P<do>сдела(?:ю|ем))\b|"
                     r"\b(?P<pledge>обеща(?:ю|ем)|(?:we|i)(?:['’]ll| will))\b", re.I)
_AFTER_PLEDGE = re.compile(r"^\s+(?:не|not|never|no longer|ли)\b", re.I)
_CONDITIONAL = re.compile(r"\b(?:если|возможно|вероятно|может быть|if|perhaps|might)\b", re.I)
_ACTION = re.compile(r"\b(?P<send>отправить|прислать|переслать|направить|send|forward)\b|"
                     r"\b(?P<return>вернуть|refund|return)\b|\b(?P<fix>исправить|устранить|fix|resolve)\b|"
                     r"\b(?P<call>позвонить|перезвонить|call)\b|\b(?P<pay>оплатить|pay)\b|"
                     r"\b(?P<prepare>подготовить|prepare)\b|\b(?P<do>сделать|do)\b", re.I)
_COMPLETED = re.compile(r"\b(?P<send>(?:отправ|направ|пересл|высл|присл)(?:ил[аи]?|ал[аи]?|лен[аоы]?|ан[аоы]?)|sent|forwarded)\b|"
                        r"\b(?P<return>вернул[аи]?|возвращ[её]н[аоы]?|refunded|returned)\b|"
                        r"\b(?P<fix>исправил[аи]?|исправлен[аоы]?|устранил[аи]?|устран[её]н[аоы]?|fixed|resolved)\b|"
                        r"\b(?P<call>позвонил[аи]?|перезвонил[аи]?|called)\b|"
                        r"\b(?P<pay>оплатил[аи]?|оплачен[аоы]?|paid)\b|"
                        r"\b(?P<prepare>подготовил[аи]?|подготовлен[аоы]?|prepared)\b|"
                        r"\b(?P<do>сделал[аи]?|сделан[аоы]?|done)\b", re.I)
_RECEIVED = re.compile(r"\b(?:получил[аи]?|получен[аоы]?|received)\b", re.I)
_REF = re.compile(r"(?:№|#|\b(?:заказ\w*|сч[её]т\w*|договор\w*|invoice|order)\s*)\s*(\d+)\b", re.I)


def message_text(subject, body):
    """Тема ответа обычно повторяет чужое письмо. Она не доказывает намерение автора."""
    body = _SIGN.split(search.strip_quotes(body or ""), 1)[0].strip()
    subject = (subject or "")[:512]
    if _INHERITED.match(subject):
        subject = ""
    return _QUOTED.sub(" ", (subject + "\n" + body).strip()), body


def _negated(match):
    before = match.string[max(0, match.start()-60):match.start()].rsplit("\n", 1)[-1]
    after = match.string[match.end():match.end()+60].split("\n", 1)[0]
    return bool(_NEGATED.search(before) or _DENIED.match(after))


def _present(pattern, line):
    return any(not _negated(m) for m in pattern.finditer(line))


def signals(text):
    positive = _present(_POSITIVE, text)
    unresolved = bool(_UNSOLVED.search(text))
    negative = unresolved or _present(_NEGATIVE, text)
    for m in _SATISFIED.finditer(text):
        if _negated(m):
            negative = True
        else:
            positive = True
    tone = "mixed" if positive and negative else "negative" if negative else "positive" if positive else None
    return {"urgent": _present(_URGENT, text), "tone": tone, "complaint": negative,
            "unresolved": unresolved, "leaving": _present(_LEAVING, text)}


def commitment(line):
    if "?" in line or _CONDITIONAL.search(line):
        return None
    for match in _INTENT.finditer(line):
        tail = line[match.end():]
        if _negated(match) or _AFTER_PLEDGE.match(tail):
            continue
        if match.lastgroup == "pledge":
            action = _ACTION.search(tail)
            if action and not _negated(action):
                return action.lastgroup
        return match.lastgroup
    return None


class FollowUps:
    """Обход от новых писем к старым. Совпадение даёт ссылку для проверки, не подтверждение."""
    def __init__(self):
        self._next = {}

    def inspect(self, row, text, promises):
        if not row["card_id"]:
            return
        thread = row["card_id"], row["peer"]
        direction = row["dir"]
        for promise in promises:
            key = (*thread, direction, promise["action"])
            later = self._next.pop(key, None)
            if not later or later["ts"] <= row["ts"]:
                continue
            refs = _REF.findall(promise["text"])
            if refs and later["refs"] and not set(refs).intersection(later["refs"]):
                continue
            promise["evidence"] = {k: v for k, v in later.items() if k != "refs"}
        for line in re.split(r"(?<=[.!?])\s+|\n+", text):
            if "?" in line or _CONDITIONAL.search(line):
                continue
            for pattern, actor in ((_COMPLETED, direction), (_RECEIVED, replies.OUT if direction == replies.IN else replies.IN)):
                for match in pattern.finditer(line):
                    if _negated(match):
                        continue
                    key = (*thread, actor, match.lastgroup or "send")
                    self._next[key] = {"message_id": row["id"], "account_id": row["account_id"],
                                       "folder": row["folder"], "ts": row["ts"], "refs": _REF.findall(line)}
