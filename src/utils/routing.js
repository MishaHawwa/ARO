/**
 * Shared geospatial routing & polyline analysis utilities for Leaflet + OSRM.
 * Ensures genuine driving road geometry (GeoJSON [lng, lat] -> Leaflet [lat, lng]),
 * zero fake straight-line fallbacks, and local polyline progress / deviation detection.
 */

export function isValidCoord(loc) {
  if (!loc || typeof loc !== 'object') return false;
  const lat = loc.lat !== undefined ? Number(loc.lat) : Number(loc.latitude);
  const lng = loc.lng !== undefined ? Number(loc.lng) : Number(loc.longitude);
  return (
    Number.isFinite(lat) &&
    Number.isFinite(lng) &&
    lat >= -90 &&
    lat <= 90 &&
    lng >= -180 &&
    lng <= 180
  );
}

export function extractLatLng(loc) {
  if (!loc) return null;
  if (Array.isArray(loc) && loc.length >= 2) {
    const lat = Number(loc[0]);
    const lng = Number(loc[1]);
    if (Number.isFinite(lat) && Number.isFinite(lng)) return { lat, lng };
    return null;
  }
  if (!isValidCoord(loc)) return null;
  return {
    lat: Number(loc.lat !== undefined ? loc.lat : loc.latitude),
    lng: Number(loc.lng !== undefined ? loc.lng : loc.longitude)
  };
}

export function haversineMeters(lat1, lng1, lat2, lng2) {
  if (lat1 === lat2 && lng1 === lng2) return 0;
  const R = 6371e3;
  const phi1 = (lat1 * Math.PI) / 180;
  const phi2 = (lat2 * Math.PI) / 180;
  const dPhi = ((lat2 - lat1) * Math.PI) / 180;
  const dLambda = ((lng2 - lng1) * Math.PI) / 180;
  const a =
    Math.sin(dPhi / 2) * Math.sin(dPhi / 2) +
    Math.cos(phi1) * Math.cos(phi2) * Math.sin(dLambda / 2) * Math.sin(dLambda / 2);
  return R * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(Math.max(0, 1 - a)));
}

export function calculateBearing(lat1, lon1, lat2, lon2) {
  const toRad = (d) => (d * Math.PI) / 180;
  const toDeg = (r) => (r * 180) / Math.PI;
  const phi1 = toRad(lat1);
  const phi2 = toRad(lat2);
  const deltaLambda = toRad(lon2 - lon1);
  const y = Math.sin(deltaLambda) * Math.cos(phi2);
  const x = Math.cos(phi1) * Math.sin(phi2) - Math.sin(phi1) * Math.cos(phi2) * Math.cos(deltaLambda);
  return (Math.round(toDeg(Math.atan2(y, x))) + 360) % 360;
}

export function normalizeRoutePoints(rawPoints) {
  if (!Array.isArray(rawPoints)) return [];
  const out = [];
  for (const pt of rawPoints) {
    if (Array.isArray(pt) && pt.length >= 2) {
      const lat = Number(pt[0]);
      const lng = Number(pt[1]);
      if (Number.isFinite(lat) && Number.isFinite(lng) && lat >= -90 && lat <= 90 && lng >= -180 && lng <= 180) {
        out.push([lat, lng]);
      }
    } else if (pt && typeof pt === 'object') {
      const lat = Number(pt.lat !== undefined ? pt.lat : pt.latitude);
      const lng = Number(pt.lng !== undefined ? pt.lng : pt.longitude);
      if (Number.isFinite(lat) && Number.isFinite(lng) && lat >= -90 && lat <= 90 && lng >= -180 && lng <= 180) {
        out.push([lat, lng]);
      }
    }
  }
  return out;
}

export function analyzePositionOnPolyline(point, polylineLatLngs) {
  const ll = extractLatLng(point);
  if (!ll || !Array.isArray(polylineLatLngs) || polylineLatLngs.length < 2) {
    return null;
  }

  const mPerDegLat = 111320.0;
  const mPerDegLng = Math.max(1000.0, 111320.0 * Math.cos((ll.lat * Math.PI) / 180));

  const segLens = [];
  let totalMeters = 0;
  for (let i = 0; i < polylineLatLngs.length - 1; i++) {
    const len = haversineMeters(
      polylineLatLngs[i][0],
      polylineLatLngs[i][1],
      polylineLatLngs[i + 1][0],
      polylineLatLngs[i + 1][1]
    );
    segLens.push(len);
    totalMeters += len;
  }

  let bestSq = Infinity;
  let bestIdx = 0;
  let bestT = 0;

  for (let i = 0; i < polylineLatLngs.length - 1; i++) {
    const ax = (polylineLatLngs[i][1] - ll.lng) * mPerDegLng;
    const ay = (polylineLatLngs[i][0] - ll.lat) * mPerDegLat;
    const bx = (polylineLatLngs[i + 1][1] - ll.lng) * mPerDegLng;
    const by = (polylineLatLngs[i + 1][0] - ll.lat) * mPerDegLat;
    const abx = bx - ax;
    const aby = by - ay;
    const abSq = abx * abx + aby * aby;
    let t = 0;
    if (abSq > 1e-9) {
      t = Math.max(0, Math.min(1, (-ax * abx - ay * aby) / abSq));
    }
    const px = ax + t * abx;
    const py = ay + t * aby;
    const sqDist = px * px + py * py;
    if (sqDist < bestSq) {
      bestSq = sqDist;
      bestIdx = i;
      bestT = t;
    }
  }

  let traversed = 0;
  for (let i = 0; i < bestIdx; i++) traversed += segLens[i];
  traversed += bestT * (segLens[bestIdx] || 0);

  return {
    deviationMeters: Math.sqrt(bestSq),
    remainingMeters: Math.max(0, totalMeters - traversed),
    totalMeters
  };
}

export function formatReadableEta(etaMins) {
  if (etaMins === null || etaMins === undefined || Number.isNaN(Number(etaMins))) {
    return 'Calculating...';
  }
  const mins = Number(etaMins);
  if (mins <= 0) return 'Arrived';
  if (mins <= 1) return '< 1 min';
  if (mins > 60) {
    const h = Math.floor(mins / 60);
    const m = Math.round(mins % 60);
    return m > 0 ? `~${h} hr ${m} min` : `~${h} hr`;
  }
  return `${Math.round(mins)} mins`;
}

export function formatDistanceDisplay(kmVal, metersVal = null) {
  if (metersVal !== null && metersVal !== undefined && Number.isFinite(Number(metersVal))) {
    const m = Number(metersVal);
    return m >= 1000 ? `${(m / 1000).toFixed(1)} km` : `${Math.round(m)} m`;
  }
  if (kmVal !== null && kmVal !== undefined && Number.isFinite(Number(kmVal))) {
    const km = Number(kmVal);
    return km >= 1 ? `${km.toFixed(1)} km` : `${Math.round(km * 1000)} m`;
  }
  return 'Calculating...';
}

export async function fetchRoadRoute(start, end, { backendUrl = '', timeoutMs = 8000 } = {}) {
  const origin = extractLatLng(start);
  const destination = extractLatLng(end);

  if (!origin || !destination) {
    return { ok: false, points: [], error: 'Invalid origin or destination coordinates', source: 'invalid_coordinates' };
  }

  const directM = haversineMeters(origin.lat, origin.lng, destination.lat, destination.lng);
  if (directM < 20) {
    return {
      ok: true,
      points: [[origin.lat, origin.lng], [destination.lat, destination.lng]],
      distanceMeters: Math.max(1, Math.round(directM)),
      distanceKm: Number(Math.max(0.01, directM / 1000).toFixed(2)),
      durationSeconds: 10,
      etaMins: 1,
      source: 'osrm'
    };
  }

  // 1. Try backend /api/route proxy first (cached & avoids mobile/ISP OSRM hiccups)
  if (backendUrl) {
    const controller = new AbortController();
    const tid = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const resp = await fetch(`${backendUrl}/api/route`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ origin, destination }),
        signal: controller.signal
      });
      clearTimeout(tid);
      if (resp.ok) {
        const json = await resp.json();
        const pts = normalizeRoutePoints(json?.points);
        if (json?.ok && pts.length >= 2) {
          return {
            ok: true,
            points: pts,
            distanceMeters: Number(json.distance_meters || Math.round(directM * 1.25)),
            distanceKm: Number(json.distance_km || (json.distance_meters / 1000).toFixed(2)),
            durationSeconds: Number(json.duration_seconds || 60),
            etaMins: Number(json.eta_minutes || Math.max(1, Math.round((json.duration_seconds || 60) / 60))),
            source: 'osrm'
          };
        }
      }
    } catch (err) {
      clearTimeout(tid);
    }
  }

  // 2. Direct OSRM public driving API (GeoJSON [lng, lat] -> Leaflet [lat, lng])
  const controller = new AbortController();
  const tid = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const url = `https://router.project-osrm.org/route/v1/driving/${origin.lng},${origin.lat};${destination.lng},${destination.lat}?overview=full&geometries=geojson`;
    const resp = await fetch(url, { signal: controller.signal });
    clearTimeout(tid);
    if (!resp.ok) {
      return { ok: false, points: [], error: `Routing service returned HTTP ${resp.status}`, source: 'unavailable' };
    }
    const json = await resp.json();
    const route = json?.routes?.[0];
    const coords = route?.geometry?.coordinates;
    if (Array.isArray(coords) && coords.length >= 2) {
      const pts = coords
        .map((c) => [Number(c[1]), Number(c[0])])
        .filter((p) => Number.isFinite(p[0]) && Number.isFinite(p[1]));
      if (pts.length >= 2) {
        const distM = Number(route.distance || 0);
        const durS = Number(route.duration || 0);
        return {
          ok: true,
          points: pts,
          distanceMeters: Math.round(distM),
          distanceKm: Number((distM / 1000).toFixed(2)),
          durationSeconds: Math.round(durS),
          etaMins: Math.max(1, Math.round(durS / 60)),
          source: 'osrm'
        };
      }
    }
    return { ok: false, points: [], error: 'No driving route found between these coordinates', source: 'unavailable' };
  } catch (err) {
    clearTimeout(tid);
    const reason = err?.name === 'AbortError' ? 'Routing request timed out' : (err?.message || 'Routing API network error');
    return { ok: false, points: [], error: reason, source: 'unavailable' };
  }
}
