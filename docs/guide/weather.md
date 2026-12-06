# Weather

The weather tile adds current conditions and a rain radar map to [Live](live.md), next to your cameras.

## Turn it on

1. Go to **Admin → Server**, tab **General**, and find **Live weather tile**.
2. Tick **Show weather and radar in Live**.
3. Enter a **Location name**, **Latitude** and **Longitude**.
4. Choose **Units** (**°F · mph** or **°C · km/h**), the **Radar zoom** (7 is closest), and whether to **Animate recent radar**.
5. Click **Save changes** in the bar at the bottom of Admin.

The location is the same for everyone who uses this SurvNG. No account or key is needed, and cameras do not restart.

## What the tile shows

- Temperature, feels-like temperature, humidity, wind and gusts.
- A radar loop of the last couple of hours. The play and pause button and the slider let you step through it. Shaded areas have no radar coverage.
- The expand button opens a large radar map with a zoom choice and **Next hours**: the temperature and chance of rain for the next twelve hours. Escape or the close button returns to the grid.

The tile can be moved, resized and made primary like a camera tile. It does not record or detect anything.

If the weather services cannot be reached, the tile keeps the last reading and marks it **Stale**.

## Privacy and terms

The weather comes from free public services: Open-Meteo for conditions and forecasts, RainViewer for radar, and OpenStreetMap for the map. They learn the area you chose. They are meant for personal, non-commercial use and offer no guarantee of availability. Conditions are a forecast model's estimate for your area, not a measurement at your home.

More detail: [Live view and playback](../live-and-playback.md#weather-tile).
