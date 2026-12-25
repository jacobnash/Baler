# Baler's Niagara check: a note for the station's owner

Someone has asked to run a short check against your Niagara station before connecting Baler to it.
This page says what the check does, so you can decide whether to allow it.

## What it does

From a computer that can reach the station, they run:

    python -m baler.single niagara-check --url https://your-station --user <the account you give them>

It asks for the password at the prompt. It does not take the password from the command line, from an
environment variable or from a file, and it does not save it anywhere.

It then reads a little from the station over its web port, in this order:

1. **oBIX** (`/obix/`): the lobby and "about" (product and version), a walk of the `config` tree
   (at most 40 requests and 2,000 points), the first few folders under `histories`, ten sample points
   with their units and facets, and one day of history for three of them. It opens one oBIX watch on
   three points, reads it once and deletes it.
2. **nhaystack** (`/haystack`), if the module is installed: sign-in, `about`, `ops`, `read` and `nav`
   to count points and histories (the component tree only if `read` fails, at most 25 `nav` requests), ten sample points, yesterday's history for three of them, and one
   watch with a 30-second lease, polled once and closed.

If a route is not there, it notes that and moves on.

Over HTTPS the station's certificate is checked. If it is the station's own (self-signed) certificate, the
check stops before sending anything and the report shows the certificate's SHA-256 fingerprint. If you
confirm that fingerprint is your station's, they run the check again with `--pin <fingerprint>`; it then
accepts that exact certificate and no other. It has no option to skip the check.

## It only reads

The program refuses to send anything that changes the station. This is checked in its code before any
request leaves, not left to the account's permissions:

- oBIX: only GET, plus POST to the `query` of a history under `histories` and to the watch service to
  make, read and delete its own watch. No PUT, no DELETE,
  no other POST (that includes invoking actions and writing values).
- nhaystack: only `about`, `ops`, `formats`, `read`, `nav`, `hisRead` and the watch ops for its own
  watch. `pointWrite`, `invokeAction`, `hisWrite`, `alarmAck`, `extended` and every other op are
  refused, whatever HTTP method would carry them.

The watches it opens are closed before it ends, and the nhaystack watch has a 30-second lease, so the
station drops it soon after even if the program is cut off. The oBIX watch keeps the station's own
lease, because changing the lease would itself be a write.

## How long it takes and how hard it pushes

At most 200 requests in all (closing its watches included), at most 4 a second, and it stops after
about two minutes whatever is left. On a
JACE expect well under a minute.

## What it sends back

It writes a plain-text file (`niagara-check-report.txt`) on the computer where it ran. Nothing is sent
anywhere by the program; the person who ran it reads the file and sends it on. You can ask to see it
first.

By default the report **does not contain**:

- the station's address, the user name or the password;
- the station's name, or the names of points, devices, folders and histories (each is replaced by a
  placeholder such as `<name-3>`);
- any point's value (replaced by its type, such as `<number value>`);
- tag names that are your station's own rather than Project Haystack's or nhaystack's (counted, not listed);
- session tokens, cookies or sign-in exchanges (removed).

It **does contain**: which sign-in methods worked; the versions the station reports (Niagara and
module versions); counts of points and histories; the kinds, units and facets of ten sample points;
how far apart history records are and their time-zone form; the protocol paths with names replaced
(such as `config/Drivers/BacnetNetwork/<name-2>/points/<name-7>/`), and the network type names in
them, like `BacnetNetwork`; a list of every request with its status, time and size; and, in full,
any answer the program didn't expect, with names, values, credentials, tokens and cookies removed.

If you agree, the person running it can add `--keep-names` so names and values stay in. The password,
tokens and cookies are removed either way.

## The account it needs

A read-only user is enough, and is what we'd ask for: it must be able to read the points and histories
you want connected, and use the oBIX and/or Haystack services. It needs no admin rights and no write or
invoke permissions. Feel free to limit it to part of the station; the report will show what it could see.

## What has been tested

The program has been tested only against stand-in servers built from public sources (the open-source
nhaystack module, the open Project Haystack and oBIX specifications). Your station may be the first real
one it meets. If anything in the report looks wrong or the station logs something odd, please say so.
