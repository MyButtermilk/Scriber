import { expect, it } from "vitest";
import { youtubeSearchResults, youtubeSourceLink, youtubeVideoId } from "./youtube-source";

const videoId = "-Ppvp4uM7Kw";

it("keeps the selected video and its time or share parameters across valid YouTube link shapes", () => {
  for (const url of [
    "WWW.YOUTU.BE/-Ppvp4uM7Kw?t=1",
    "//www.youtube.com/watch?list=PLdemo&v=-Ppvp4uM7Kw",
    "https://youtube.com/shorts/-Ppvp4uM7Kw?v=abcdefghijk",
    "https://music.youtube.com/watch/?v=-Ppvp4uM7Kw&list=PLdemo#t=35",
    "www.youtube-nocookie.com/embed/-Ppvp4uM7Kw/?start=20#t=30",
    "https://youtube.com/live/-Ppvp4uM7Kw?v=abcdefghijk",
  ]) {
    expect(youtubeVideoId(url)).toBe(videoId);
    expect(youtubeSourceLink(url)?.href).toBe(youtubeSearchResults({ videoId, url }, videoId)[0].url);
  }
});

it("rejects ambiguous, traversal, port, or malformed sources before linking or selecting", () => {
  for (const url of [
    "https://youtube.com/watch?v=-Ppvp4uM7KwExtra",
    "https://youtube.com/watch?v=-Ppvp4uM7Kw&v=abcdefghijk",
    "https://youtube.com/watch?v=-Ppvp4uM7Kw&%76=abcdefghijk",
    "https://youtube.com/watch?v=-Ppvp4uM7Kw#/watch?v=abcdefghijk",
    "https://youtube.com/watch?x=1;v=abcdefghijk&v=-Ppvp4uM7Kw",
    "https://youtube.com/playlist?list=PLdemo&v=-Ppvp4uM7Kw",
    "https://youtube.com/embed/videoseries?list=PLdemo",
    "https://youtube.com/shorts/-Ppvp4uM7Kw/extra",
    "https://youtube.com/shorts/%2e%2e/watch?v=-Ppvp4uM7Kw",
    "https://youtube.com:8080/watch?v=-Ppvp4uM7Kw",
    "https://youtu.be/-Ppvp\n4uM7Kw",
  ]) {
    expect(youtubeVideoId(url)).toBe("");
    expect(youtubeSourceLink(url)).toBeNull();
    expect(() => youtubeSearchResults({ items: [{ videoId, url }] })).toThrow("Invalid YouTube results");
  }
});

it("keeps a valid result when an earlier item has a contradictory path and ID", () => {
  const items = [
    { videoId, url: "https://youtube.com/shorts/abcdefghijk?v=-Ppvp4uM7Kw" },
    { videoId, url: "https://youtu.be/-Ppvp4uM7Kw?t=90" },
  ];
  expect(youtubeSearchResults({ items })).toMatchObject([items[1]]);
});
