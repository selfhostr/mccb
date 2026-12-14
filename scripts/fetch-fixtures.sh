#!/bin/sh
# Download the public PST/OST sample files used by the tests into tests/fixtures/.
# Every file is checked against a SHA-256, so a changed upstream file fails loudly
# instead of silently changing what the tests exercise. Sources: tests/fixtures/SOURCES.txt.
# Files already present with the right checksum are kept. Usage: scripts/fetch-fixtures.sh [dir]
set -eu

DEST="${1:-$(dirname "$0")/../tests/fixtures}"
mkdir -p "$DEST"

PST_EXTRACTOR=https://raw.githubusercontent.com/epfromer/pst-extractor/7d08ef9bc7112c23275fa948306c76bba6e24fba/src/__tests__/testdata
JAVA_LIBPST=https://raw.githubusercontent.com/rjohnsondev/java-libpst/f158a64acf2a0e46ac3bd699bc7a5a8da6c40d26/src/test/resources
ASPOSE_JAVA=https://raw.githubusercontent.com/aspose-email/Aspose.Email-for-Java/cf4567e54f7979e7296c99bcae2c6477385d7735/Examples/src/main/resources/outlook
ASPOSE_NET=https://raw.githubusercontent.com/aspose-email/Aspose.Email-for-.NET/88cb2da311382bbbba6d14813127b0e6b3854c12/Examples/Data/MAPI

# name | sha256 | url
FILES="
enron.pst|6152489de3472be6f1f840935d34b6dbf5f62b025dd015929ea9cf66eb5a5b46|$PST_EXTRACTOR/enron.pst
pstextractortest.ost|daacd8d441428634e103b7c1e37fe1e5909256cc917551667049b5e84dfcf5f0|$PST_EXTRACTOR/pstextractortest%40outlook.com.ost
mtnman1965.ost|b884f6313e3507aaa38c1a70fecf2d9e4689923065a3324b61d4ae12887c862d|$PST_EXTRACTOR/mtnman1965%40outlook.com.ost
dist-list.pst|c86841da106036b5abe5a2141dc7644cbb2bf8b504873515eb35a2efeb8c28ac|$JAVA_LIBPST/dist-list.pst
aspose-outlook.pst|1ef470d59e27ad415123fd95f774ea6e7b2f7722da23bb80ae9bc9e6a9fa1b41|$ASPOSE_JAVA/Outlook.pst
aspose-sub-corrupt.pst|b925c067aab122bd1a80725d04e1b9c6baab22782d77b26afb2d1e3d17ed3b7b|$ASPOSE_JAVA/Sub.pst
aspose-sample-contacts.pst|cbf444be5030b513626c5b0fe6c4f754299397c8afc8396dd2d94c6c701b9885|$ASPOSE_JAVA/SampleContacts.pst
aspose-sample.ost|5ff8bc133935a03fad8241f271a604e1cc41e36640d6538d6bcc9bd39e6d9866|$ASPOSE_NET/SampleOstFile.ost
aspose-test-part0.pst|a8b44df51cbebfad5f687a4cb3401e69e91ae6a496113527f8565f7ad09b4e6a|$ASPOSE_NET/Chunks/Test_part0.pst
"

echo "$FILES" | while IFS='|' read -r name sum url; do
  [ -n "$name" ] || continue
  if [ -f "$DEST/$name" ] && [ "$(sha256sum "$DEST/$name" | cut -d' ' -f1)" = "$sum" ]; then
    echo "ok       $name"; continue
  fi
  tmp="$DEST/.$name.part"
  if ! curl -fsSL --retry 3 -o "$tmp" "$url"; then echo "FAILED   $name (download: $url)" >&2; rm -f "$tmp"; exit 1; fi
  got=$(sha256sum "$tmp" | cut -d' ' -f1)
  if [ "$got" != "$sum" ]; then echo "FAILED   $name (sha256 $got, expected $sum)" >&2; rm -f "$tmp"; exit 1; fi
  mv "$tmp" "$DEST/$name"; echo "fetched  $name"
done
