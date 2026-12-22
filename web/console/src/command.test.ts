import { expect, it } from "vitest";
import { commandArgs } from "./command";

it.each([
  ["python -m http.server 8000", ["python", "-m", "http.server", "8000"]],
  ['python -c "print(\'hello world\')"', ["python", "-c", "print('hello world')"]],
  ["sh -c 'echo hello; exec sleep 30'", ["sh", "-c", "echo hello; exec sleep 30"]],
  ['program "" \'\' a\\ b', ["program", "", "", "a b"]],
  ['program "a\\\\b" "a\\qb"', ["program", "a\\b", "a\\qb"]],
  ["program pre' middle 'post", ["program", "pre middle post"]],
  ["program $HOME `whoami`", ["program", "$HOME", "`whoami`"]],
  [" \n\t", []],
])("preserves the argument boundaries in %s", (command, expected) => {
  expect(commandArgs(command as string)).toEqual(expected);
});

it.each(['python "unterminated', "python 'unterminated", "python trailing\\"])("rejects malformed command %s", command => {
  expect(() => commandArgs(command)).toThrow();
});
