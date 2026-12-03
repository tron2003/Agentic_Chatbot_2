"""
Regenerate src/agentic_chatbot/data/common_words_en.txt (needs: pip install wordfreq).

Lists English words with a Zipf frequency of 3.5 or more and their frequency x10.
services/doc_keywords.py uses it to tell ordinary words ("city", "review") from names
("Kestrel", "Redis") when it picks a document's routing keywords.
"""

from pathlib import Path

from wordfreq import iter_wordlist, zipf_frequency

OUT = Path(__file__).resolve().parents[1] / "src" / "agentic_chatbot" / "data" / "common_words_en.txt"
HEADER = (
    "# English words with a Zipf frequency of 3.5 or more, with the frequency x10 (54 = 5.4 ~ once per 250,000 words).\n"
    "# Source: the wordfreq package (https://github.com/rspeer/wordfreq), data CC BY-SA 4.0.\n"
    "# Used by services/doc_keywords.py to tell ordinary words from names. Regenerate: python scripts/build_common_words.py\n"
)


def main() -> None:
    rows = []
    for word in iter_wordlist("en"):
        if not (word.isascii() and word.isalpha()):
            continue
        z = zipf_frequency(word, "en")
        if z < 3.5:
            break
        rows.append(f"{word} {int(z * 10)}")
    OUT.write_text(HEADER + "\n".join(rows) + "\n", encoding="utf-8")
    print(f"Wrote {len(rows)} words to {OUT}")


if __name__ == "__main__":
    main()
