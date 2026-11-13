import { z } from "zod";

/**
 * Business / website name rule for the booking form — the frontend
 * half of backend/apps/bookings/validators.py::is_valid_name, and kept
 * in step with it by shared/contracts/name-validation.json, which both
 * test suites run.
 *
 * 2–150 characters. Letters, combining marks, numbers and "_" anywhere;
 * whitespace and & . , ' - in the middle. It can't start with a mark or
 * punctuation, and ends only in a letter/mark/number/"_" or . , )
 *
 * This used to be /^[\w][\w\s&.,'-]{1,148}[\w.,)]$/u with a comment
 * saying it mirrored the backend "exactly". It didn't: in JavaScript
 * \w is ASCII-only even with the u flag, so "Café Müller" or
 * "हिंदी वेब" passed the server and was refused by the form. Unicode
 * property escapes (\p{L} letters, \p{M} marks, \p{N} numbers) are what
 * Python's unicodedata-based check actually accepts. Marks are included
 * because Devanagari, Tamil, Thai and others spell ordinary words with
 * them ("हिंदी" ends in a vowel sign). The leading lookahead refuses a
 * run of more than four marks in a row — real scripts stack at most
 * three or four on a letter; longer towers are "zalgo" text — matching
 * NAME_MAX_MARKS_IN_A_ROW in the backend.
 */
export const BOOKING_NAME_PATTERN =
  /^(?![\s\S]*\p{M}{5})[\p{L}\p{N}_][\p{L}\p{M}\p{N}_\s&.,'-]{0,148}[\p{L}\p{M}\p{N}_.,)]$/u;

export const BOOKING_NAME_MESSAGE = "Only letters, numbers, spaces and & . , ' - are allowed";

export const bookingNameSchema = z
  .string()
  .trim()
  .min(2, "Must be at least 2 characters")
  .regex(BOOKING_NAME_PATTERN, BOOKING_NAME_MESSAGE);