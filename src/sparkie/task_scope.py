"""Identify explicit task retractions and replacements in final meeting turns."""
import re

from .wake import ADDRESS


CLAUSE = re.compile(r"([^.!?。！？\n]+)([.!?。！？]+|\n|$)")
RETRACTION = re.compile(
    r"(?:please\s+)?(?:drop|cancel|skip)\s+(?:the\s+)?(.+?)\s+"
    r"(?:check|lookup|research|review|task|report|draft|comparison)(?:\s+please)?", re.I)
REPLACEMENT = re.compile(
    r"(?:(?:we(?:['’](?:re|ve)| (?:are|have))?|let['’]s)\s+(?:just\s+)?)?"
    r"(?:switch(?:ed|ing)?|mov(?:e|ed|ing)|chang(?:e|ed|ing))\s+from\s+(.+?)\s+to\s+(.+)", re.I)
INSTEAD = re.compile(r"(?:(?:please|let['’]s)\s+)?(?:use|choose|book)\s+(.+?)\s+instead of\s+(.+)", re.I)
GENERIC_REFERENCES = {"all", "everything", "it", "old", "that", "this", "previous", "same"}


def words(text):
    return re.findall(r"[^\W_]+", re.sub(r"['’]s\b", "", text.casefold()))


def obsolete_references(text):
    for clause, punctuation in CLAUSE.findall(text):
        if "?" in punctuation or "？" in punctuation:
            continue
        part = ADDRESS.sub("", clause, count=1).strip(" \t,，:")
        if match := RETRACTION.fullmatch(part):
            yield words(match[1])
        elif match := REPLACEMENT.fullmatch(part):
            if words(match[1]) != words(match[2]):
                yield words(match[1])
        elif match := INSTEAD.fullmatch(part):
            if words(match[1]) != words(match[2]):
                yield words(match[2])


def refers_to_job(reference, job):
    if not reference or not any(len(word) > 2 and word not in GENERIC_REFERENCES for word in reference):
        return False
    needle = " " + " ".join(reference) + " "
    return any(needle in " " + " ".join(words(job.get(key) or "")) + " "
               for key in ("request", "artifact_title"))
