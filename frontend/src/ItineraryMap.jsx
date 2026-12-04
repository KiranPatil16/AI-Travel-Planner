
import { useEffect } from "react";
import {
  MapContainer,
  Marker,
  Popup,
  TileLayer,
  useMap,
} from "react-leaflet";
import L from "leaflet";
import "leaflet/dist/leaflet.css";
import "./ItineraryMap.css";

const markerIcon = new L.Icon({
  iconUrl: new URL(
    "leaflet/dist/images/marker-icon.png",
    import.meta.url
  ).href,
  iconRetinaUrl: new URL(
    "leaflet/dist/images/marker-icon-2x.png",
    import.meta.url
  ).href,
  shadowUrl: new URL(
    "leaflet/dist/images/marker-shadow.png",
    import.meta.url
  ).href,
  iconSize: [25, 41],
  iconAnchor: [12, 41],
  popupAnchor: [1, -34],
  shadowSize: [41, 41],
});

function parseCoordinates(activity) {
  const latitude = activity.latitude ?? activity.lat;
  const longitude = activity.longitude ?? activity.lon;

  if (latitude != null && longitude != null) {
    const lat = Number(latitude);
    const lon = Number(longitude);

    if (
      Number.isFinite(lat) &&
      Number.isFinite(lon) &&
      lat >= -90 &&
      lat <= 90 &&
      lon >= -180 &&
      lon <= 180
    ) {
      return [lat, lon];
    }
  }

  return null;
}

function FitMarkers({ places }) {
  const map = useMap();

  useEffect(() => {
    if (places.length === 1) {
      map.setView(places[0].coordinates, 14);
    } else if (places.length > 1) {
      const bounds = L.latLngBounds(
        places.map((place) => place.coordinates)
      );

      map.fitBounds(bounds, {
        padding: [35, 35],
        maxZoom: 14,
      });
    }
  }, [map, places]);

  return null;
}

function safeHttpUrl(value) {
  if (typeof value !== "string") return null;

  try {
    const url = new URL(value);

    return url.protocol === "https:" || url.protocol === "http:"
      ? url.href
      : null;
  } catch {
    return null;
  }
}

export default function ItineraryMap({ itinerary }) {
  const days = Array.isArray(itinerary?.itinerary)
    ? itinerary.itinerary
    : [];

  const places = days.flatMap((day) =>
    (Array.isArray(day.activities) ? day.activities : []).flatMap(
      (activity) => {
        const coordinates = parseCoordinates(activity);

        if (!coordinates) return [];

        return [{
          ...activity,
          coordinates,
          dayNumber: day.day,
        }];
      }
    )
  );

  // Avoid duplicate markers for the same place and coordinates.
  const uniquePlaces = places.filter(
    (place, index, all) =>
      all.findIndex(
        (other) =>
          other.title === place.title &&
          other.coordinates[0] === place.coordinates[0] &&
          other.coordinates[1] === place.coordinates[1]
      ) === index
  );

  const unmappedPlaces = days.flatMap((day) =>
    (Array.isArray(day.activities) ? day.activities : [])
      .filter((activity) => !parseCoordinates(activity))
      .map((activity) => ({
        ...activity,
        dayNumber: day.day,
      }))
  );

  const uniqueUnmappedPlaces = unmappedPlaces.filter(
    (place, index, all) =>
      all.findIndex((other) => other.title === place.title) === index
  );

  return (
    <section className="itinerary-map-section">
      <div className="itinerary-map-heading">
        <div>
          <p className="itinerary-map-eyebrow">EXPLORE YOUR ROUTE</p>
          <h2>Trip map</h2>
          <p className="itinerary-map-description">
            Explore available itinerary locations. Select a marker
            to view its activity details and source.
          </p>
        </div>

        <span className="itinerary-map-count">
          {uniquePlaces.length} mapped{" "}
          {uniquePlaces.length === 1 ? "place" : "places"}
        </span>
      </div>

      {uniquePlaces.length === 0 ? (
        <div className="itinerary-map-empty">
          <span className="itinerary-map-empty-icon">⌖</span>
          <h3>No coordinates available</h3>
          <p>
            This itinerary does not currently contain usable place
            coordinates. The map will not invent marker locations.
          </p>
        </div>
      ) : (
        <div className="itinerary-map-frame">
          <MapContainer
            center={uniquePlaces[0].coordinates}
            zoom={12}
            scrollWheelZoom
            className="itinerary-leaflet-map"
          >
            <TileLayer
              attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
              url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"
            />

            <FitMarkers places={uniquePlaces} />

            {uniquePlaces.map((place, index) => (
              <Marker
                key={`${place.title}-${place.coordinates.join("-")}-${index}`}
                position={place.coordinates}
                icon={markerIcon}
              >
                <Popup>
                  <div className="itinerary-map-popup">
                    <p className="itinerary-map-popup-day">
                      Day {place.dayNumber}
                      {place.time ? ` · ${place.time}` : ""}
                    </p>

                    <strong>{place.title}</strong>

                    {place.location && (
                      <p>{place.location}</p>
                    )}

                    {place.category && (
                      <span className="itinerary-map-popup-category">
                        {place.category}
                      </span>
                    )}

                    {safeHttpUrl(place.source_url) && (
                      <p>
                        <a
                          href={safeHttpUrl(place.source_url)}
                          target="_blank"
                          rel="noopener noreferrer"
                        >
                          View place source ↗
                        </a>
                      </p>
                    )}
                  </div>
                </Popup>
              </Marker>
            ))}
          </MapContainer>
        </div>
      )}

      <p className="itinerary-map-attribution">
        Map tiles © OpenStreetMap contributors. Only available,
        validated coordinates are displayed.
      </p>
      {uniqueUnmappedPlaces.length > 0 && (
        <div className="itinerary-map-unmapped">
          <h3>Places not yet mapped</h3>
          <p>
            These locations are in your itinerary, but verified coordinates
            are not currently available for their map pins.
          </p>
          <ul>
            {uniqueUnmappedPlaces.map((place, index) => (
              <li key={`${place.title || "place"}-${index}`}>
                <strong>{place.title || "Unnamed place"}</strong>
                {" — Day "}{place.dayNumber}
                {place.location && <span> · {place.location}</span>}
                {safeHttpUrl(place.source_url) && (
                  <>
                    {" · "}
                    <a
                      href={safeHttpUrl(place.source_url)}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      Source
                    </a>
                  </>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}

    </section>
  );
}
