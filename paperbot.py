import json
import random
import re
import time
from typing import Dict
import feedparser
from atproto import Client, client_utils
import shutil
import subprocess
import hashlib
import tempfile
import os

MAX_POSTS_PER_RUN = int(os.environ.get("MAX_POSTS_PER_RUN", "10"))
MAX_QUEUE_AGE = 3 * 24 * 3600  # seconds a paper may wait before it is skipped
MAX_FAILURES = 3  # give up on a run after this many failed posts


class ArxivBot:
    def __init__(self, handle: str, password: str):
        self.client = Client()
        self.client.login(handle, password)

    def _render_with_typst(self, title: str, abstract: str, authors: str) -> bytes:
        """Render abstract image using Typst. Returns PNG bytes or raises exception."""
        # Read template
        template_path = os.path.join(os.path.dirname(__file__), "abstract_template.typ")
        with open(template_path, "r") as f:
            template = f.read()

        # Escape special Typst characters in user data
        def escape_typst(text: str) -> str:
            # Escape backslashes first, then other special chars
            text = text.replace("\\", "\\\\")
            text = text.replace("#", "\\#")
            text = text.replace("$", "\\$")
            text = text.replace("*", "\\*")
            text = text.replace("_", "\\_")
            text = text.replace("@", "\\@")
            text = text.replace("<", "\\<")
            text = text.replace(">", "\\>")
            text = text.replace("`", "\\`")
            text = text.replace("[", "\\[")
            text = text.replace("]", "\\]")
            return text

        def format_typst(text: str) -> str:
            return escape_typst(text)

        # Populate template
        content = template.replace("{{TITLE}}", format_typst(title))
        content = content.replace("{{AUTHORS}}", format_typst(authors))
        content = content.replace("{{ABSTRACT}}", format_typst(abstract))

        # Create temp files with unique names
        content_hash = hashlib.md5(content.encode()).hexdigest()[:8]
        temp_dir = tempfile.gettempdir()
        typ_path = os.path.join(temp_dir, f"abstract_{content_hash}.typ")
        png_path = os.path.join(temp_dir, f"abstract_{content_hash}.png")

        try:
            # Write populated template
            with open(typ_path, "w") as f:
                f.write(content)

            # Compile with Typst
            result = subprocess.run(
                ["typst", "compile", typ_path, png_path, "--format", "png"],
                capture_output=True,
                text=True,
                timeout=10,
            )

            if result.returncode != 0:
                raise Exception(f"Typst compilation failed: {result.stderr}")

            # Read PNG bytes
            with open(png_path, "rb") as f:
                return f.read()

        finally:
            # Cleanup temp files
            for path in [typ_path, png_path]:
                if os.path.exists(path):
                    try:
                        os.remove(path)
                    except:
                        pass  # Ignore cleanup errors

    def create_abstract_image(self, title: str, abstract: str, authors: str) -> bytes:
        """Generate a formatted PNG image of the paper abstract using Typst"""
        return self._render_with_typst(title, abstract, authors)

    def create_post(self, title: str, link: str, description: str, authors: str):
        """Create a Bluesky post with paper details and abstract image"""
        # Shortened post text (abstract will be in image)
        post_text = f"📈🤖\n{title}\nBy {authors}\n"

        # Generate abstract image
        image_data = self.create_abstract_image(title, description, authors)

        # Upload image with abstract as alt text
        upload = self.client.upload_blob(image_data)

        # Create embed with image
        embed = {
            "$type": "app.bsky.embed.images",
            "images": [
                {
                    "alt": description,  # Full abstract as alt text for accessibility
                    "image": upload.blob,
                }
            ],
        }

        # Create and send post with image
        post_builder = client_utils.TextBuilder().link("arXiv", link).text(post_text)
        self.client.send_post(post_builder, embed=embed)

    def get_arxiv_feed(self, subject: str = "econ.GN+econ.TH") -> Dict:
        """Fetch and parse arxiv RSS feed"""
        feed = feedparser.parse(f"https://rss.arxiv.org/rss/{subject}")
        return {
            entry.link.strip(): {
                "title": entry.title.strip(),
                "link": entry.link.strip(),
                "description": (
                    entry.description.split("Abstract:", 1)[1].strip()
                    if "Abstract:" in entry.description
                    else entry.description.strip()
                ),
                "authors": ", ".join(
                    [name.split()[-1] for name in entry.author.split(", ")][:3]
                )
                + (" et al" if len(entry.author.split(", ")) > 3 else ""),
            }
            for entry in feed.entries
        }

    @staticmethod
    def load_archive(archive_file: str) -> Dict:
        try:
            with open(archive_file, "r") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}

    @staticmethod
    def save_archive(archive: Dict, archive_file: str) -> None:
        tmp = archive_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(archive, f)
        os.replace(tmp, archive_file)

    def run(self, archive_file: str = "combined.json"):
        """Main bot loop.

        Archive entries carry a "posted" field: False means queued, True means
        posted, "skipped" means it sat in the queue too long. Entries without
        the field predate the queue and were already posted. Progress is saved
        after every post so an interrupted run never causes duplicates.
        """
        archive = self.load_archive(archive_file)
        now = time.time()

        # Queue any papers we have not seen before
        for k, v in self.get_arxiv_feed().items():
            if k not in archive:
                archive[k] = {**v, "posted": False, "queued_at": now}

        # Drop stale queue entries so a backlog can never grow without bound
        for v in archive.values():
            if v.get("posted", True) is False and now - v.get("queued_at", now) > MAX_QUEUE_AGE:
                v["posted"] = "skipped"

        queue = [k for k, v in archive.items() if v.get("posted", True) is False]
        self.save_archive(archive, archive_file)
        print(f"{len(queue)} papers queued; posting up to {MAX_POSTS_PER_RUN} this run")

        if queue:
            posted = failed = 0
            for i, k in enumerate(queue[:MAX_POSTS_PER_RUN]):
                if i:
                    time.sleep(random.randint(60, 300))
                v = archive[k]
                try:
                    self.create_post(v["title"], v["link"], v["description"], v["authors"])
                except Exception as e:
                    failed += 1
                    print(f"Failed to post {k}: {e!r}")
                    if failed >= MAX_FAILURES:
                        break
                    continue
                v["posted"] = True
                posted += 1
                self.save_archive(archive, archive_file)
                print(f"Posted {k}")
            print(f"Posted {posted}, failed {failed}, {len(queue) - posted} still queued")
            if failed and not posted:
                raise SystemExit(1)
            return

        # Post a random old paper if nothing new is waiting
        old = [v for v in archive.values() if v.get("posted", True) is True]
        if len(old) > 2:
            paper = random.choice(old)
            self.create_post(
                paper["title"], paper["link"], paper["description"], paper.get("authors", "")
            )


def main():
    import os

    bot = ArxivBot(os.environ["BSKYBOT"], os.environ["BSKYPWD"])
    bot.run()


if __name__ == "__main__":
    main()
