# Aidon – notatki

## Ręczna rejestracja palety (`/aidon/manual-pallet`)

Backend: `aidon/manual_pallet.py`, API `api/aidon/manual-pallet/check|register/`.
Audyt: tabela `aidon_manualpalletregistration` (admin Django → Aidon → Ręczne rejestracje palet, tylko podgląd).

Zasady, których NIE wolno zmieniać bez sprawdzenia BitronMesBetter (`main.py`):

- `product = 'MANUAL'` i `db_board_id` ujemne (-1, -2, …). Synchronizacja AOI liczy znacznik jako
  `MAX(db_board_id) WHERE product = <host MySQL>`. Dodatnie id z hostem AOI = MES pominie prawdziwe palety z AOI.
- Ujemne id sprawiają też, że gdy paleta normalnie przejdzie przez AOI, `close_previous_active_pallets`
  sama zamknie wpis ręczny (`db_board_id < nowy`).
- Kolejność slotów = `place_num`: 1 lewy górny, 2 prawy górny, 3 prawy dolny, 4 lewy dolny.
  **Do potwierdzenia na linii**: czy AOI (`subboardid`) numeruje sloty tak samo. FCT mapuje SN do gniazda po `place_num`.

## DO ZROBIENIA / DO DECYZJI

- [x] **SN bez AOI PASS = BLOKADA** (bez „force AOI”). Zapisu nie da się wykonać, gdy któryś SN:
      nigdy nie był w AOI (`sn_never_in_aoi`) albo jego ostatni wynik z AOI to FAIL (`sn_aoi_fail`).
      Liczą się tylko wpisy z AOI (palety `MANUAL` są pomijane). Płytka naprawiona i puszczona
      ponownie przez AOI z wynikiem PASS przechodzi. Kod: `analyse()` → `blockers`, `register()` → 400 `blocked`.
- [ ] Brak logowania – każdy ma dostęp, pole „Operator” jest opcjonalne. Rozważyć obowiązkowe.
- [ ] ICT out w MES (`update_pallet_sn_results`) nie sprawdza, czy cokolwiek zaktualizował –
      jeśli paleta została zamknięta ręcznie w trakcie ICT, wyniki ICT przepadną po cichu.
- [ ] `close_previous_active_pallets` w MES nie filtruje po `product` – AOI z jednej linii może zamknąć
      aktywną paletę drugiej linii, jeśli numery palet się powtarzają między liniami.
- [ ] Obie tabele (`PalletFullInfo`, `SnToBoard`) są edytowalne w adminie Django bez walidacji –
      rozważyć tryb tylko do odczytu.
