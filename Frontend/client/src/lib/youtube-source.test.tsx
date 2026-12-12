import { expect, it } from "vitest";
import { youtubeSearchResults, youtubeSourceLink, youtubeVideoId } from "./youtube-source";

const videoId = "-Ppvp4uM7Kw";

it.each([
  "WWW.YOUTU.BE/-Ppvp4uM7Kw?t=1",
  "//www.youtube.com/watch?list=PLdemo&v=-Ppvp4uM7Kw",
  "https://youtube.com/shorts/-Ppvp4uM7Kw?v=abcdefghijk",
  "https://music.youtube.com/watch/?v=-Ppvp4uM7Kw&list=PLdemo#t=35",
  "youtube.com?v=-Ppvp4uM7Kw",
  "www.youtube-nocookie.com/embed/-Ppvp4uM7Kw/?start=20#t=30",
  "http://www.youtube.com/v/-Ppvp4uM7Kw",
  "https://youtube.com/live/-Ppvp4uM7Kw?v=abcdefghijk",
  "https://youtu.be/-Ppvp4uM7Kw?si=discard#comment",
])("keeps the selected video and its time or share parameters in %s", (url) => {
  expect(youtubeVideoId(url)).toBe(videoId);
  expect(youtubeSourceLink(url)?.href).toBe(youtubeSearchResults({ videoId, url }, videoId)[0].url);
});

it.each([
  "https://youtube.com/watch?v=-Ppvp4uM7KwExtra",
  "https://youtu.be/-Ppvp4uM7KwExtra",
  "https://youtube.com/watch?v=-Ppvp4uM7Kw&v=abcdefghijk",
  "https://youtube.com/watch?v=-Ppvp4uM7Kw&%76=abcdefghijk",
  "https://youtube.com/watch?v=-Ppvp4uM7Kw#/watch?v=abcdefghijk",
  "https://youtube.com/embed/-Ppvp4uM7Kw#/shorts/abcdefghijk",
  "https://youtube.com/watch?v=-Ppvp4uM7Kw#!/embed/abcdefghijk",
  "https://youtube.com/watch?x=1;v=abcdefghijk&v=-Ppvp4uM7Kw",
  "https://youtube.com/watch?v=-Ppvp4uM7Kw#v=abcdefghijk",
  "https://youtube.com/e/abcdefghijk?v=-Ppvp4uM7Kw",
  "https://youtube.com/playlist?list=PLdemo&v=-Ppvp4uM7Kw",
  "https://youtube.com/@channel/live?v=-Ppvp4uM7Kw",
  "https://youtube.com/results?search_query=demo&v=-Ppvp4uM7Kw",
  "https://youtube.com/embed/videoseries?list=PLdemo",
  "https://youtube.com/embed/live_stream?channel=abc",
  "https://youtube.com/shorts/-Ppvp4uM7Kw/extra",
  "https://youtube.com/shorts/../watch?v=-Ppvp4uM7Kw",
  "https://youtube.com/shorts/%2e%2e/watch?v=-Ppvp4uM7Kw",
  "https://youtube.com/watch;redirect?v=-Ppvp4uM7Kw",
  "https://youtube.com:8080/watch?v=-Ppvp4uM7Kw",
  "https://youtu.be/-Ppvp4uM7Kw/extra",
  "https://youtu.be/abc?v=-Ppvp4uM7Kw",
  "https://youtu.be/-Ppvp\n4uM7Kw",
])("rejects ambiguous or malformed sources before linking or selecting %s", (url) => {
  expect(youtubeVideoId(url)).toBe("");
  expect(youtubeSourceLink(url)).toBeNull();
  expect(() => youtubeSearchResults({ items: [{ videoId, url }] })).toThrow("Invalid YouTube results");
});

it("keeps a valid result when an earlier item has a contradictory path and ID", () => {
  const items = [
    { videoId, url: "https://youtube.com/shorts/abcdefghijk?v=-Ppvp4uM7Kw" },
    { videoId, url: "https://youtu.be/-Ppvp4uM7Kw?t=90" },
  ];
  expect(youtubeSearchResults({ items })).toMatchObject([items[1]]);
});
