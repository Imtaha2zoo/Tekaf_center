set -e
cd ~/teckaf
RAW="https://github.com/Imtaha2zoo/Tekaf_center/raw/main/Tekaf-Center.apk"

# پوشه تکراری
if [ -d github-kit ]; then git rm -r -q --cached github-kit || true; rm -rf github-kit; fi

# حروف کوچک برای Pages و هم‌خوانی مسیر
[ -d Docs ] && git mv Docs docs
[ -d docs/Screenshots ] && git mv docs/Screenshots docs/screenshots

# README: مسیر عکس‌ها نسبت به ریشه، لینک apk به raw
sed -i -e 's#src="screenshots/#src="docs/screenshots/#g' \
       -e 's#Docs/#docs/#g' -e 's#docs/Screenshots/#docs/screenshots/#g' \
       -e "s#href=\"[^\"]*Tekaf-Center\.apk\"#href=\"$RAW\"#g" README.md

# index.html: مسیر عکس‌ها نسبت به خود docs، لینک apk به raw
sed -i -e 's#docs/screenshots/#screenshots/#g' -e 's#docs/Screenshots/#screenshots/#g' \
       -e 's#Screenshots/#screenshots/#g' -e 's#src="docs/#src="#g' \
       -e "s#href=\"[^\"]*Tekaf-Center\.apk\"#href=\"$RAW\"#g" docs/index.html

git add -A
git commit -m "fix: image paths, folder case, apk raw link, remove duplicate kit" || echo "[i] تغییری نبود"
git push
echo
echo "تمام. حالا در سایت: Settings -> Pages -> Branch: main, Folder: /docs -> Save"
echo "لندینگ: https://imtaha2zoo.github.io/Tekaf_center/"
