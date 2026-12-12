"""
Pobiera i rozpakowuje DVS-Gesture za pomoca biblioteki tonic.

Dlaczego osobny skrypt: standardowe pobieranie tonic wysyla User-Agent "tonic",
a serwer figshare potrafi na to odpowiedziec pustym plikiem (w logu: "0it",
potem "File not found or corrupted"). Tu podmieniamy User-Agent na przegladarkowy
i dalej korzystamy z calego mechanizmu tonic (redirecty, MD5, rozpakowanie).

Uzycie:
    python download_dvs_gesture.py                    # -> DvsGesture/data
    python download_dvs_gesture.py --data-dir /sciezka
"""
import argparse
import os
import sys

import tonic
from tonic import download_utils

BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def archive_path(data_dir, train):
    name = "ibmGestureTrain.tar.gz" if train else "ibmGestureTest.tar.gz"
    return os.path.join(data_dir, "DVSGesture", name)


def fetch(data_dir, train):
    split = "train" if train else "test"
    print(f"\n=== DVS-Gesture [{split}] ===")
    try:
        ds = tonic.datasets.DVSGesture(save_to=data_dir, train=train)
    except Exception as e:  # tonic zglasza RuntimeError / URLError / OSError
        path = archive_path(data_dir, train)
        size = os.path.getsize(path) if os.path.isfile(path) else None
        print(f"BLAD pobierania ({type(e).__name__}): {e}")
        if size == 0:
            print("Plik archiwum ma 0 bajtow: serwer odrzucil zadanie "
                  "(blokada sieci / proxy / firewall?).")
        elif size is not None:
            print(f"Plik ma {size} bajtow, ale suma MD5 sie nie zgadza "
                  "(przerwane pobieranie) - uruchom skrypt ponownie.")
        print("Jesli to siec tej maszyny: pobierz plik w przegladarce z\n"
              f"  {tonic.datasets.DVSGesture.train_url if train else tonic.datasets.DVSGesture.test_url}\n"
              f"i zapisz jako {path} - tonic go zweryfikuje i rozpakuje.")
        return False

    events, label = ds[0]
    print(f"OK: {len(ds)} probek, przyklad: {len(events)} zdarzen, klasa {label}")
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", default="DvsGesture/data")
    args = ap.parse_args()

    download_utils.USER_AGENT = BROWSER_UA  # czytany przy kazdym zadaniu HTTP

    ok = all([fetch(args.data_dir, True), fetch(args.data_dir, False)])
    if not ok:
        sys.exit(1)
    print("\nGotowe. Mozesz uruchomic: python dvs_gesture_spiker.py")


if __name__ == "__main__":
    main()