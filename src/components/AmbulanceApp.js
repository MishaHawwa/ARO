import React, { useState, useEffect, useCallback, useRef } from 'react';
import io from 'socket.io-client';
import { MapContainer, TileLayer, Marker, Popup, Polyline, useMap } from 'react-leaflet';
import L from 'leaflet';
import 'leaflet/dist/leaflet.css';
import useLocationTracking from '../hooks/useLocationTracking';
import {
  fetchRoadRoute,
  normalizeRoutePoints,
  analyzePositionOnPolyline,
  haversineMeters,
  formatReadableEta,
  formatDistanceDisplay
} from '../utils/routing';

const API_BASE_URL = process.env.REACT_APP_API_URL || (window.location.hostname === 'localhost' ? 'http://localhost:5000' : 'https://aro-backend-tvkq.onrender.com');

// Leaflet icon setup
delete L.Icon.Default.prototype._getIconUrl;
try {
  L.Icon.Default.mergeOptions({
    iconRetinaUrl: require('leaflet/dist/images/marker-icon-2x.png'),
    iconUrl: require('leaflet/dist/images/marker-icon.png'),
    shadowUrl: require('leaflet/dist/images/marker-shadow.png'),
  });
} catch (e) {
  L.Icon.Default.mergeOptions({
    iconRetinaUrl: 'https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.7.1/images/marker-icon-2x.png',
    iconUrl: 'https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.7.1/images/marker-icon.png',
    shadowUrl: 'https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.7.1/images/marker-shadow.png',
  });
}

const FLEET_UNITS = [
  { id: 'b1c0d054-8d8a-42d6-b4fc-aecfb77f0007', alias: 'Unit KA-B1C0', label: 'Bhatkal Main Road' },
  { id: 'b1c0d054-8d8a-42d6-b4fc-aecfb77f0008', alias: 'Unit KA-B1C1', label: 'Bhatkal Coastal' },
  { id: 'b2d0b054-8d8a-42d6-b4fc-aecfb77f36d0', alias: 'Unit KA-B2D0', label: 'Bhatkal Emergency Unit' },
  { id: 'b1c0d054-8d8a-42d6-b4fc-aecfb77f0009', alias: 'Unit KA-B1C2', label: 'Bhatkal Taluk Hospital' },
  { id: 'h1c0d054-8d8a-42d6-b4fc-aecfb77f0005', alias: 'Unit KA-H1C0', label: 'Honnavar Port' },
  { id: 'h1c0d054-8d8a-42d6-b4fc-aecfb77f0006', alias: 'Unit KA-H1C1', label: 'Honnavar Taluk Center' },
  { id: 'a1c0d054-8d8a-42d6-b4fc-aecfb77f0002', alias: 'Unit KA-A1C0', label: 'Mangalore Kadri' },
  { id: 'a1c0d054-8d8a-42d6-b4fc-aecfb77f0003', alias: 'Unit KA-A1C1', label: 'Mangalore Kankanady' }
];

const driverPatientIcon = L.divIcon({
  className: 'cra-driver-patient-marker',
  html: `<div style="background:#ef4444;color:white;border:2px solid white;border-radius:50%;width:32px;height:32px;display:flex;align-items:center;justify-content:center;box-shadow:0 3px 8px rgba(0,0,0,0.3);font-size:16px;">📍</div>`,
  iconSize: [32, 32],
  iconAnchor: [16, 32]
});

const driverHospitalIcon = L.divIcon({
  className: 'cra-driver-hospital-marker',
  html: `<div style="background:#10b981;color:white;border:2px solid white;border-radius:50%;width:32px;height:32px;display:flex;align-items:center;justify-content:center;box-shadow:0 3px 8px rgba(0,0,0,0.3);font-size:16px;">🏥</div>`,
  iconSize: [32, 32],
  iconAnchor: [16, 32]
});

const createDriverAmbulanceIcon = (heading = 0) => L.divIcon({
  className: 'cra-driver-amb-marker',
  html: `<div style="width:40px;height:40px;display:flex;align-items:center;justify-content:center;transform:rotate(${heading || 0}deg);transition:transform 0.3s ease;"><div style="background:#d32f2f;color:white;border:2px solid white;border-radius:50%;width:34px;height:34px;display:flex;align-items:center;justify-content:center;box-shadow:0 4px 10px rgba(0,0,0,0.3);font-size:18px;">🚑</div></div>`,
  iconSize: [40, 40],
  iconAnchor: [20, 20]
});

function RouteBoundsFitter({ start, end, routePoints = [], fitTrigger = 0, disabled = false }) {
  const map = useMap();
  const lastFitRef = useRef('');

  useEffect(() => {
    if (!map || disabled) return;
    const pts = [];
    if (start?.lat && start?.lng) pts.push([start.lat, start.lng]);
    if (end?.lat && end?.lng) pts.push([end.lat, end.lng]);
    if (Array.isArray(routePoints) && routePoints.length >= 2) {
      const step = Math.max(1, Math.floor(routePoints.length / 20));
      for (let i = 0; i < routePoints.length; i += step) {
        pts.push(routePoints[i]);
      }
      pts.push(routePoints[routePoints.length - 1]);
    }
    if (pts.length === 0) return;

    const key = `${fitTrigger}:${start ? 1 : 0}:${end ? `${end.lat.toFixed(3)},${end.lng.toFixed(3)}` : 0}:${routePoints.length > 1 ? 1 : 0}`;
    if (key === lastFitRef.current) return;
    lastFitRef.current = key;

    try {
      if (pts.length >= 2) {
        map.fitBounds(pts, { padding: [55, 55], maxZoom: 16, animate: true });
      } else {
        map.setView(pts[0], 14);
      }
    } catch (e) {}
  }, [map, start?.lat, start?.lng, end?.lat, end?.lng, routePoints, fitTrigger, disabled]);

  return null;
}

function MapRecenter({ center, enabled = false, onUserDrag }) {
  const map = useMap();

  useEffect(() => {
    if (!map) return;
    const onDrag = () => { if (onUserDrag) onUserDrag(); };
    map.on('dragstart', onDrag);
    return () => { map.off('dragstart', onDrag); };
  }, [map, onUserDrag]);

  useEffect(() => {
    if (enabled && center && center[0] && center[1]) {
      map.panTo(center, { animate: true, duration: 0.7 });
    }
  }, [center, enabled, map]);
  return null;
}

export default function AmbulanceApp() {
  const params = new URLSearchParams(window.location.search);
  const initialAmbId = params.get('id') || 'b1c0d054-8d8a-42d6-b4fc-aecfb77f0007';

  const [isLoggedIn, setIsLoggedIn] = useState(false);
  const [ambulanceId, setAmbulanceId] = useState(initialAmbId);
  const [socket, setSocket] = useState(null);
  const [socketStatus, setSocketStatus] = useState('disconnected');
  const [status, setStatus] = useState('idle'); // idle, assigned, en_route_to_patient, en_route_to_hospital, arrived_at_hospital
  const [assignment, setAssignment] = useState(null);
  const [myLocation, setMyLocation] = useState(null);
  const [lastGpsTime, setLastGpsTime] = useState(null);
  const [gpsPermissionError, setGpsPermissionError] = useState(null);
  const [roadRoute, setRoadRoute] = useState([]);
  const [isLoadingRoute, setIsLoadingRoute] = useState(false);
  const [routeError, setRouteError] = useState(null);
  const [isFollowing, setIsFollowing] = useState(false);
  const [fitTrigger, setFitTrigger] = useState(0);
  const [routeRetryNonce, setRouteRetryNonce] = useState(0);
  const [routeInfo, setRouteInfo] = useState({
    totalDistanceKm: null,
    totalDistanceMeters: null,
    totalDurationSeconds: null,
    distanceKm: null,
    distanceMeters: null,
    etaMins: null,
    etaSeconds: null
  });

  const socketRef = useRef(socket);
  const myLocationRef = useRef(myLocation);
  const assignmentRef = useRef(assignment);
  const latestRouteRef = useRef([]);
  const lastFetchTimeRef = useRef(0);
  const lastFetchOriginRef = useRef(null);
  const lastFetchDestRef = useRef(null);
  const lastFetchPhaseRef = useRef(null);
  const isFetchingRef = useRef(false);

  useEffect(() => {
    socketRef.current = socket;
    myLocationRef.current = myLocation;
    assignmentRef.current = assignment;
  });

  // Direct device GPS acquisition for manual retry or login refresh
  const requestDeviceGps = useCallback(() => {
    if (!navigator.geolocation) {
      setGpsPermissionError('Geolocation is not supported by your browser or device.');
      return;
    }
    setGpsPermissionError(null);
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        const coords = {
          lat: pos.coords.latitude,
          lng: pos.coords.longitude
        };
        const ts = new Date().toISOString();
        setMyLocation(coords);
        setLastGpsTime(ts);
        setGpsPermissionError(null);
        const curSocket = socketRef.current;
        const curAssign = assignmentRef.current;
        const curToken = curAssign?.tracking_token || curAssign?.trackingToken;
        const speedKmh = pos.coords.speed ? Math.round(pos.coords.speed * 3.6 * 10) / 10 : 0;
        if (curSocket && curSocket.connected) {
          curSocket.emit('update_location', {
            role: 'driver',
            ambulance_id: ambulanceId,
            ambulanceId,
            emergency_id: curAssign?.emergency_id,
            emergencyId: curAssign?.emergency_id,
            tripId: curAssign?.trip_id || (curAssign?.emergency_id ? `trip_${curAssign.emergency_id}` : undefined),
            trackingToken: curToken,
            tracking_token: curToken,
            lat: coords.lat,
            lng: coords.lng,
            latitude: coords.lat,
            longitude: coords.lng,
            speed: speedKmh,
            speed_unit: 'kmh',
            heading: pos.coords.heading || 0,
            accuracy: pos.coords.accuracy,
            route_geometry: latestRouteRef.current,
            timestamp: ts
          });
        } else {
          const headers = { 'Content-Type': 'application/json' };
          if (curToken) headers['X-Tracking-Token'] = curToken;
          fetch(`${API_BASE_URL}/api/ambulance/${ambulanceId}/location`, {
            method: 'POST',
            headers,
            body: JSON.stringify({
              ambulance_id: ambulanceId,
              emergency_id: curAssign?.emergency_id,
              tracking_token: curToken,
              lat: coords.lat,
              lng: coords.lng,
              speed: speedKmh,
              speed_unit: 'kmh',
              heading: pos.coords.heading || 0,
              accuracy: pos.coords.accuracy,
              timestamp: ts
            })
          }).catch(err => console.warn('Could not post initial ambulance location:', err));
        }
      },
      (err) => {
        let msg = 'Unable to obtain GPS signal.';
        if (err.code === 1) msg = 'Location permission denied. Please enable location access in browser settings to track ambulance.';
        else if (err.code === 2) msg = 'Position unavailable. Please ensure GPS is active on your device.';
        else if (err.code === 3) msg = 'GPS request timed out. Retrying...';
        setGpsPermissionError(msg);
      },
      { enableHighAccuracy: true, timeout: 10000, maximumAge: 0 }
    );
  }, [ambulanceId]);

  // WebSocket Connection (stable without tearing down on GPS updates)
  useEffect(() => {
    if (isLoggedIn) {
      setSocketStatus('reconnecting');
      const newSocket = io(API_BASE_URL, {
        reconnection: true,
        reconnectionAttempts: Infinity,
        reconnectionDelay: 1000,
        reconnectionDelayMax: 5000
      });
      setSocket(newSocket);

      const syncSocketRooms = () => {
        const loc = myLocationRef.current;
        const curEmgId = assignmentRef.current?.emergency_id || assignmentRef.current?.emergencyId;
        const curTok = assignmentRef.current?.tracking_token || assignmentRef.current?.trackingToken;
        newSocket.emit('join_ambulance', {
          ambulance_id: ambulanceId,
          ambulanceId,
          trackingToken: curTok,
          tracking_token: curTok,
          lat: loc?.lat,
          lng: loc?.lng
        });
        if (curEmgId) {
          newSocket.emit('join_trip', { tripId: `trip_${curEmgId}`, trackingToken: curTok, tracking_token: curTok });
        }
      };

      newSocket.on('connect', () => {
        setSocketStatus('connected');
        syncSocketRooms();
      });

      newSocket.on('reconnect', () => {
        setSocketStatus('connected');
        syncSocketRooms();
        requestDeviceGps();
      });

      newSocket.on('disconnect', () => {
        setSocketStatus('reconnecting');
      });

      newSocket.on('new_assignment', (data) => {
        console.log('New assignment received:', data);
        setAssignment(data);
        setStatus('assigned');
        setIsFollowing(false);
        setFitTrigger(n => n + 1);
        setRouteError(null);

        const pts = normalizeRoutePoints(data.route_geometry);
        if (pts.length >= 2) {
          setRoadRoute(pts);
          latestRouteRef.current = pts;
          lastFetchTimeRef.current = Date.now();
          lastFetchDestRef.current = data.patient_location || null;
          lastFetchPhaseRef.current = 'assigned';
        } else {
          setRoadRoute([]);
          latestRouteRef.current = [];
          lastFetchTimeRef.current = 0;
        }

        const tripId = data.trip_id || `trip_${data.emergency_id}`;
        const tok = data.tracking_token || data.trackingToken;
        newSocket.emit('join_trip', { tripId, trackingToken: tok, tracking_token: tok });

        const dKm = data.distance ?? data.distance_km ?? null;
        const totKm = data.total_distance_km ?? dKm;
        const dMeters = data.distance_meters ?? (dKm !== null ? Math.round(dKm * 1000) : null);
        const totMeters = data.total_distance_meters ?? (totKm !== null ? Math.round(totKm * 1000) : dMeters);
        const etaS = data.eta_seconds ?? (data.eta !== undefined ? data.eta * 60 : null);
        setRouteInfo(prev => ({
          ...prev,
          totalDistanceKm: totKm ?? prev.totalDistanceKm,
          totalDistanceMeters: totMeters ?? prev.totalDistanceMeters,
          totalDurationSeconds: etaS ?? prev.totalDurationSeconds,
          distanceKm: dKm ?? prev.distanceKm,
          distanceMeters: dMeters ?? prev.distanceMeters,
          etaMins: data.eta ?? prev.etaMins,
          etaSeconds: etaS ?? prev.etaSeconds
        }));
        if (navigator.vibrate) navigator.vibrate([300, 100, 300]);
      });

      const handleBroadcastUpdate = (update) => {
        if (!update) return;
        const curEmgId = assignmentRef.current?.emergency_id || assignmentRef.current?.emergencyId;
        const upEmgId = update.emergencyId || update.emergency_id;
        if (curEmgId && upEmgId && String(upEmgId) !== String(curEmgId)) return;

        if (update.role === 'citizen') {
          const patLat = update.lat !== undefined ? update.lat : update.latitude;
          const patLng = update.lng !== undefined ? update.lng : update.longitude;
          if (typeof patLat === 'number' && typeof patLng === 'number') {
            setAssignment(prev => prev ? ({
              ...prev,
              patient_location: { lat: patLat, lng: patLng }
            }) : prev);
          }
        }
        if (Array.isArray(update.route_geometry) && update.route_geometry.length >= 2) {
          const hasLocalRoute = latestRouteRef.current && latestRouteRef.current.length >= 2;
          if (!hasLocalRoute || update.route_recalculated) {
            const pts = normalizeRoutePoints(update.route_geometry);
            if (pts.length >= 2) {
              setRoadRoute(pts);
              latestRouteRef.current = pts;
              setRouteError(null);
            }
          }
        }
        if (
          update.eta !== undefined ||
          update.eta_seconds !== undefined ||
          update.distance_km !== undefined ||
          update.distanceKm !== undefined ||
          update.distance_meters !== undefined
        ) {
          setRouteInfo(prev => ({
            ...prev,
            totalDistanceKm: update.total_distance_km ?? prev.totalDistanceKm,
            totalDistanceMeters: update.total_distance_meters ?? prev.totalDistanceMeters,
            etaMins: update.eta !== undefined ? update.eta : (update.eta_seconds !== undefined ? Math.max(1, Math.round(update.eta_seconds / 60)) : prev.etaMins),
            etaSeconds: update.eta_seconds ?? prev.etaSeconds,
            distanceKm: update.distance_km ?? update.distanceKm ?? prev.distanceKm,
            distanceMeters: update.distance_meters ?? update.distanceMeters ?? prev.distanceMeters
          }));
        }
      };

      newSocket.on('location_broadcast', handleBroadcastUpdate);
      newSocket.on('ambulance:location:updated', handleBroadcastUpdate);
      newSocket.on('ambulance_update', handleBroadcastUpdate);

      return () => {
        setSocketStatus('disconnected');
        newSocket.close();
      };
    } else {
      setSocketStatus('disconnected');
    }
  }, [isLoggedIn, ambulanceId, requestDeviceGps]);

  // Genuine Real-Time Browser GPS Tracking via Single Authoritative Reusable Hook
  const {
    isTracking,
    trackingStatus,
    telemetry,
    errorMessage,
    startTracking,
    stopTracking
  } = useLocationTracking({
    socket,
    ambulanceId,
    emergencyId: assignment?.emergency_id || assignment?.emergencyId,
    trackingToken: assignment?.tracking_token || assignment?.trackingToken,
    status,
    enabled: true,
    apiBaseUrl: API_BASE_URL,
    routeGeometryRef: latestRouteRef,
    transmissionInterval: 2000,
    minDistanceMeters: 1.0,
    onLocationUpdate: ({ location, timestamp }) => {
      setMyLocation(location);
      if (timestamp) setLastGpsTime(timestamp);
      setGpsPermissionError(null);
    }
  });

  const activeOrigin = myLocation || assignment?.ambulance?.location;
  const activeDestination = status === 'en_route_to_hospital' ? assignment?.hospital?.location : assignment?.patient_location;

  // Dynamic OSRM Road Routing with Deviation Detection & Polyline Remaining Metrics
  useEffect(() => {
    const isActiveTrip = assignment && (status === 'assigned' || status === 'en_route_to_patient' || status === 'en_route_to_hospital');
    if (!isActiveTrip || !activeOrigin?.lat || !activeOrigin?.lng || !activeDestination?.lat || !activeDestination?.lng) {
      return;
    }

    const phaseChanged = lastFetchPhaseRef.current && lastFetchPhaseRef.current !== status && (status === 'en_route_to_hospital' || status === 'en_route_to_patient');
    const destMovedM = lastFetchDestRef.current
      ? haversineMeters(lastFetchDestRef.current.lat, lastFetchDestRef.current.lng, activeDestination.lat, activeDestination.lng)
      : 0;

    let deviationM = null;
    if (!phaseChanged && destMovedM < 30 && roadRoute.length >= 2) {
      const analysis = analyzePositionOnPolyline(activeOrigin, roadRoute);
      if (analysis) {
        deviationM = analysis.deviationMeters;
        if (deviationM <= 65) {
          const remM = Math.max(10, Math.round(analysis.remainingMeters));
          const remKm = Number((remM / 1000).toFixed(1));
          setRouteInfo(prev => {
            const totM = prev.totalDistanceMeters || Math.round(analysis.totalMeters) || remM;
            const totS = prev.totalDurationSeconds || (prev.etaSeconds || Math.round((totM / 1000 / 35) * 3600));
            const scaledS = Math.max(30, Math.round((remM / Math.max(1, totM)) * totS));
            return {
              ...prev,
              distanceKm: remKm,
              distanceMeters: remM,
              etaMins: Math.max(1, Math.round(scaledS / 60)),
              etaSeconds: scaledS
            };
          });
        }
      }
    }

    const now = Date.now();
    const elapsed = now - lastFetchTimeRef.current;
    const movedM = lastFetchOriginRef.current
      ? haversineMeters(lastFetchOriginRef.current.lat, lastFetchOriginRef.current.lng, activeOrigin.lat, activeOrigin.lng)
      : 999;

    const needsFetch =
      roadRoute.length < 2 ||
      phaseChanged ||
      destMovedM >= 30 ||
      (deviationM !== null && deviationM > 65 && elapsed >= 10000) ||
      (elapsed >= 20000 && movedM >= 25);

    if (!needsFetch || isFetchingRef.current) return;

    isFetchingRef.current = true;
    lastFetchTimeRef.current = now;
    lastFetchOriginRef.current = { lat: activeOrigin.lat, lng: activeOrigin.lng };
    lastFetchDestRef.current = { lat: activeDestination.lat, lng: activeDestination.lng };
    lastFetchPhaseRef.current = status;

    let cancelled = false;
    setIsLoadingRoute(true);

    fetchRoadRoute(activeOrigin, activeDestination, { backendUrl: API_BASE_URL, timeoutMs: 8000 })
      .then((res) => {
        if (cancelled) return;
        if (res.ok && res.points.length >= 2) {
          const hadRoute = roadRoute.length >= 2;
          setRoadRoute(res.points);
          latestRouteRef.current = res.points;
          setRouteError(null);
          setRouteInfo({
            totalDistanceKm: res.distanceKm,
            totalDistanceMeters: res.distanceMeters,
            totalDurationSeconds: res.durationSeconds,
            distanceKm: res.distanceKm,
            distanceMeters: res.distanceMeters,
            etaMins: res.etaMins,
            etaSeconds: res.durationSeconds
          });
          if (!hadRoute || phaseChanged) setFitTrigger(n => n + 1);

          if (socketRef.current && socketRef.current.connected && assignmentRef.current) {
            const emgId = assignmentRef.current.emergency_id;
            const tok = assignmentRef.current.tracking_token || assignmentRef.current.trackingToken;
            socketRef.current.emit('update_location', {
              role: 'driver',
              ambulanceId,
              ambulance_id: ambulanceId,
              emergencyId: emgId,
              emergency_id: emgId,
              tripId: `trip_${emgId}`,
              trackingToken: tok,
              tracking_token: tok,
              lat: activeOrigin.lat,
              lng: activeOrigin.lng,
              latitude: activeOrigin.lat,
              longitude: activeOrigin.lng,
              route_geometry: res.points,
              route_source: 'osrm',
              route_recalculated: true,
              distance_km: res.distanceKm,
              distance_meters: res.distanceMeters,
              total_distance_km: res.distanceKm,
              total_distance_meters: res.distanceMeters,
              eta: res.etaMins,
              eta_seconds: res.durationSeconds,
              status,
              timestamp: new Date().toISOString()
            });
          }
        } else {
          setRouteError(res.error || 'Road routing unavailable. Retrying...');
          setTimeout(() => {
            if (!cancelled) setRouteRetryNonce(n => n + 1);
          }, 6000);
        }
      })
      .finally(() => {
        isFetchingRef.current = false;
        if (!cancelled) setIsLoadingRoute(false);
      });

    return () => {
      cancelled = true;
    };
  }, [
    assignment?.emergency_id,
    status,
    activeOrigin?.lat,
    activeOrigin?.lng,
    activeDestination?.lat,
    activeDestination?.lng,
    roadRoute.length,
    routeRetryNonce,
    ambulanceId
  ]);

  const respondToAssignment = async (accepted) => {
    try {
      const assignToken = assignment.tracking_token || assignment.trackingToken;
      if (socket && assignment) {
        socket.emit('driver_status_update', {
          ambulance_id: ambulanceId,
          emergency_id: assignment.emergency_id,
          tracking_token: assignToken,
          status: accepted ? 'en_route_to_patient' : 'idle'
        });
      }

      const respHeaders = { 'Content-Type': 'application/json' };
      if (assignToken) respHeaders['X-Tracking-Token'] = assignToken;
      const resp = await fetch(`${API_BASE_URL}/api/ambulance/${ambulanceId}/respond`, {
        method: 'POST',
        headers: respHeaders,
        body: JSON.stringify({
          accepted,
          emergency_id: assignment.emergency_id,
          tracking_token: assignToken,
          patient_location: assignment.patient_location,
          emergency_type: assignment.emergency_type,
          severity: assignment.severity,
          hospital: assignment.hospital,
          eta: assignment.eta,
          location: myLocation,
          lat: myLocation?.lat,
          lng: myLocation?.lng
        })
      });
      const respJson = resp.ok ? await resp.json() : null;

      if (accepted) {
        if (respJson?.route_geometry && Array.isArray(respJson.route_geometry) && respJson.route_geometry.length >= 2) {
          const pts = normalizeRoutePoints(respJson.route_geometry);
          if (pts.length >= 2) {
            setRoadRoute(pts);
            latestRouteRef.current = pts;
            setRouteError(null);
          }
        } else {
          lastFetchTimeRef.current = 0;
        }
        if (respJson?.distance_km || respJson?.eta) {
          setRouteInfo(prev => ({
            ...prev,
            totalDistanceKm: respJson.total_distance_km ?? respJson.distance_km ?? prev.totalDistanceKm,
            totalDistanceMeters: respJson.total_distance_meters ?? respJson.distance_meters ?? prev.totalDistanceMeters,
            distanceKm: respJson.distance_km ?? prev.distanceKm,
            distanceMeters: respJson.distance_meters ?? prev.distanceMeters,
            etaMins: respJson.eta ?? prev.etaMins,
            etaSeconds: respJson.eta_seconds ?? prev.etaSeconds
          }));
        }
        setStatus('en_route_to_patient');
        setIsFollowing(false);
        setFitTrigger(n => n + 1);
      } else {
        setAssignment(null);
        setRoadRoute([]);
        latestRouteRef.current = [];
        setStatus('idle');
      }
    } catch (e) {
      console.error(e);
    }
  };

  const updateStatus = async (newStatus) => {
    try {
      const curTok = assignment?.tracking_token || assignment?.trackingToken;
      if (socket && assignment) {
        socket.emit('driver_status_update', {
          ambulance_id: ambulanceId,
          emergency_id: assignment.emergency_id,
          tracking_token: curTok,
          status: newStatus
        });
      }

      const statusHeaders = { 'Content-Type': 'application/json' };
      if (curTok) statusHeaders['X-Tracking-Token'] = curTok;
      await fetch(`${API_BASE_URL}/api/ambulance/${ambulanceId}/status`, {
        method: 'POST',
        headers: statusHeaders,
        body: JSON.stringify({ status: newStatus, emergency_id: assignment?.emergency_id, tracking_token: curTok })
      });
      if (newStatus === 'en_route_to_hospital') {
        setRoadRoute([]);
        latestRouteRef.current = [];
        lastFetchTimeRef.current = 0;
        setFitTrigger(n => n + 1);
      }
      setStatus(newStatus);
      setIsFollowing(false);
      if (newStatus === 'arrived_at_hospital') {
        setTimeout(() => {
          setAssignment(null);
          setRoadRoute([]);
          latestRouteRef.current = [];
          setStatus('idle');
        }, 4000);
      }
    } catch (e) {
      console.error(e);
    }
  };

  const formatDriverCountdown = () => {
    if (status === 'arrived_at_hospital') return 'Arrived';
    return formatReadableEta(routeInfo.etaMins ?? assignment?.eta);
  };

  const formatDistance = () => {
    if (routeInfo.distanceKm !== null && routeInfo.distanceKm !== undefined) {
      return formatDistanceDisplay(routeInfo.distanceKm, routeInfo.distanceMeters);
    }
    return assignment?.distance ? formatDistanceDisplay(assignment.distance, assignment.distance_meters) : 'Calculating...';
  };

  const formatTotalDistance = () => {
    const totKm = routeInfo.totalDistanceKm ?? routeInfo.distanceKm ?? assignment?.total_distance_km ?? assignment?.distance;
    const totM = routeInfo.totalDistanceMeters ?? routeInfo.distanceMeters ?? assignment?.total_distance_meters;
    return formatDistanceDisplay(totKm, totM);
  };

  const renderStatusBadge = () => {
    switch (status) {
      case 'idle': return <span style={{ background: '#e8f5e9', color: '#2e7d32', padding: '6px 16px', borderRadius: 20, fontSize: 13, fontWeight: 'bold' }}>🟢 Available</span>;
      case 'assigned': return <span style={{ background: '#fff3e0', color: '#ef6c00', padding: '6px 16px', borderRadius: 20, fontSize: 13, fontWeight: 'bold' }}>⚡ New Job</span>;
      default: return <span style={{ background: '#e3f2fd', color: '#1565c0', padding: '6px 16px', borderRadius: 20, fontSize: 13, fontWeight: 'bold' }}>🚨 En Route</span>;
    }
  };

  const currentUnit = FLEET_UNITS.find(u => u.id === ambulanceId);
  const unitDisplayName = currentUnit ? `${currentUnit.alias} (${currentUnit.label})` : `Unit ${ambulanceId.substring(0, 6)}`;

  if (!isLoggedIn) {
    return (
      <div style={{ padding: 40, fontFamily: "'Segoe UI', Tahoma, Geneva, Verdana, sans-serif", background: '#f5f5f7', color: '#333', minHeight: '100vh', display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center' }}>
        <h1 style={{ fontSize: '2.5rem', marginBottom: '10px', color: '#d32f2f' }}>Emergency App</h1>
        <h2 style={{ fontSize: '1.4rem', fontWeight: 400, color: '#666', marginBottom: '35px' }}>Driver Portal</h2>
        
        <div style={{ background: 'white', padding: '40px', borderRadius: '16px', width: '100%', maxWidth: '440px', boxShadow: '0 10px 30px rgba(0,0,0,0.08)', textAlign: 'center', boxSizing: 'border-box' }}>
          <label style={{ display: 'block', marginBottom: '10px', color: '#666', fontWeight: 'bold', fontSize: '0.95rem' }}>Select Assigned Vehicle Unit:</label>
          <select 
            value={ambulanceId} 
            onChange={(e) => setAmbulanceId(e.target.value)}
            style={{ width: '100%', padding: '14px', fontSize: 16, marginBottom: 28, background: '#f9f9f9', color: '#d32f2f', border: '1px solid #e0e0e0', borderRadius: '10px', fontWeight: 'bold' }}
          >
            {FLEET_UNITS.map(u => (
              <option key={u.id} value={u.id}>{u.alias} — {u.label}</option>
            ))}
          </select>
          <button onClick={() => setIsLoggedIn(true)} style={{ width: '100%', padding: '16px', fontSize: 18, background: '#d32f2f', color: 'white', border: 'none', borderRadius: '10px', cursor: 'pointer', fontWeight: 'bold', boxShadow: '0 4px 14px rgba(211, 47, 47, 0.3)' }}>
            Start Shift
          </button>
        </div>
      </div>
    );
  }

  return (
    <div style={{ fontFamily: "'Segoe UI', Tahoma, Geneva, Verdana, sans-serif", minHeight: '100vh', display: 'flex', flexDirection: 'column', background: '#f5f5f7', color: '#333' }}>
      {/* Top Navbar */}
      <div style={{ padding: '14px 24px', background: 'white', borderBottom: '1px solid #eee', display: 'flex', justifyContent: 'space-between', alignItems: 'center', boxShadow: '0 2px 10px rgba(0,0,0,0.04)', position: 'sticky', top: 0, zIndex: 1000, flexWrap: 'wrap', gap: '10px' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
          <span style={{ fontSize: '1.5rem' }}>🚑</span>
          <div>
            <span style={{ fontSize: '0.75rem', color: '#888', textTransform: 'uppercase', letterSpacing: '0.5px' }}>Vehicle Unit</span>
            <div style={{ fontSize: '1.2rem', color: '#d32f2f', fontWeight: 'bold' }}>{unitDisplayName}</div>
          </div>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: '12px', background: '#0f172a', color: 'white', padding: '6px 14px', borderRadius: '20px', fontSize: '0.78rem', fontFamily: 'monospace' }}>
          <span style={{ color: trackingStatus === 'live' ? '#4ade80' : '#facc15' }}>● {trackingStatus.toUpperCase()}</span>
          <span>{activeOrigin ? `${activeOrigin.lat.toFixed(4)}, ${activeOrigin.lng.toFixed(4)}` : 'Locking GPS...'}</span>
          <span style={{ color: socketStatus === 'connected' ? '#38bdf8' : '#fbbf24' }}>| {socketStatus === 'connected' ? 'Socket Live' : 'Reconnecting'}</span>
          <span>| {lastGpsTime ? new Date(lastGpsTime).toLocaleTimeString() : 'Waiting'}</span>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: '16px' }}>
          {renderStatusBadge()}
          <button 
            onClick={() => setIsLoggedIn(false)} 
            style={{ padding: '7px 16px', background: '#f5f5f7', color: '#555', border: '1px solid #ccc', borderRadius: '8px', cursor: 'pointer', fontWeight: 'bold', fontSize: 13 }}
          >
            End Shift
          </button>
        </div>
      </div>

      {/* Main Content */}
      <div style={{ padding: '24px', maxWidth: '1200px', margin: '0 auto', width: '100%', boxSizing: 'border-box', flex: 1, display: 'flex', flexDirection: 'column' }}>

        {gpsPermissionError && (
          <div style={{ background: '#fee2e2', border: '1px solid #ef4444', color: '#991b1b', padding: '14px 20px', borderRadius: '12px', marginBottom: '18px', display: 'flex', justifyContent: 'space-between', alignItems: 'center', boxShadow: '0 2px 8px rgba(239, 68, 68, 0.15)' }}>
            <div style={{ fontWeight: 600, fontSize: '0.95rem' }}>⚠️ {gpsPermissionError}</div>
            <button onClick={requestDeviceGps} style={{ background: '#b91c1c', color: 'white', border: 'none', padding: '8px 16px', borderRadius: '8px', cursor: 'pointer', fontWeight: 'bold', fontSize: '0.85rem' }}>Retry GPS</button>
          </div>
        )}

        {status === 'idle' && (
          <div style={{ padding: '80px 40px', flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', textAlign: 'center', background: 'white', borderRadius: '16px', border: '1px solid #eee', boxShadow: '0 4px 12px rgba(0,0,0,0.03)' }}>
            <div style={{ fontSize: '4.5rem', marginBottom: '24px' }}>📡</div>
            <h3 style={{ fontSize: '1.6rem', margin: '0 0 10px 0', color: '#222' }}>Waiting for dispatch...</h3>
            <p style={{ color: '#666', maxWidth: '380px', lineHeight: '1.6', fontSize: '1rem', margin: 0 }}>You are online and marked as available. When an emergency is requested nearby, your screen will alert you immediately.</p>
          </div>
        )}

        {status === 'assigned' && assignment && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '20px' }}>
            <div style={{ background: '#ffebee', padding: 28, borderRadius: 16, boxShadow: '0 10px 25px rgba(211, 47, 47, 0.1)', border: '1px solid #ffcdd2' }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '16px' }}>
                <h1 style={{ color: '#d32f2f', margin: 0, fontSize: '1.8rem', display: 'flex', alignItems: 'center', gap: '10px' }}>
                  ⚠️ NEW EMERGENCY DISPATCH
                </h1>
                <span style={{ background: '#d32f2f', color: 'white', padding: '6px 14px', borderRadius: 20, fontSize: 13, fontWeight: 'bold' }}>Immediate Action</span>
              </div>
              
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: '14px', marginBottom: '22px' }}>
                <div style={{ background: 'white', padding: '16px', borderRadius: '10px', boxShadow: '0 2px 6px rgba(0,0,0,0.04)' }}>
                  <div style={{ fontSize: '0.8rem', color: '#888', textTransform: 'uppercase', fontWeight: 'bold' }}>Condition</div>
                  <div style={{ fontSize: '1.15rem', fontWeight: 'bold', color: '#d32f2f', marginTop: '4px' }}>{assignment.emergency_type} ({assignment.severity})</div>
                </div>
                <div style={{ background: 'white', padding: '16px', borderRadius: '10px', boxShadow: '0 2px 6px rgba(0,0,0,0.04)' }}>
                  <div style={{ fontSize: '0.8rem', color: '#888', textTransform: 'uppercase', fontWeight: 'bold' }}>Road Distance & ETA</div>
                  <div style={{ fontSize: '1.15rem', fontWeight: 'bold', color: '#2e7d32', marginTop: '4px' }}>{formatDistance()} • {formatDriverCountdown()}</div>
                </div>
                <div style={{ background: 'white', padding: '16px', borderRadius: '10px', boxShadow: '0 2px 6px rgba(0,0,0,0.04)' }}>
                  <div style={{ fontSize: '0.8rem', color: '#888', textTransform: 'uppercase', fontWeight: 'bold' }}>Patient Coordinates</div>
                  <div style={{ fontSize: '0.98rem', fontWeight: 'bold', color: '#0f172a', marginTop: '4px', fontFamily: 'monospace' }}>
                    {assignment.patient_location ? `${assignment.patient_location.lat.toFixed(5)}, ${assignment.patient_location.lng.toFixed(5)}` : 'Acquired'}
                  </div>
                </div>
                <div style={{ background: 'white', padding: '16px', borderRadius: '10px', boxShadow: '0 2px 6px rgba(0,0,0,0.04)' }}>
                  <div style={{ fontSize: '0.8rem', color: '#888', textTransform: 'uppercase', fontWeight: 'bold' }}>Assigned Hospital</div>
                  <div style={{ fontSize: '1.1rem', fontWeight: 'bold', color: '#1565c0', marginTop: '4px' }}>{assignment.hospital?.name}</div>
                </div>
              </div>

              <div style={{ display: 'flex', gap: 16 }}>
                <button 
                  onClick={() => respondToAssignment(true)}
                  style={{ flex: 1, padding: 18, fontSize: 19, background: '#d32f2f', color: 'white', border: 'none', borderRadius: 12, cursor: 'pointer', fontWeight: 'bold', boxShadow: '0 4px 14px rgba(211, 47, 47, 0.35)', transition: 'transform 0.1s' }}
                >
                  ✓ ACCEPT DISPATCH
                </button>
                <button 
                  onClick={() => respondToAssignment(false)}
                  style={{ flex: 1, padding: 18, fontSize: 19, background: 'white', color: '#d32f2f', border: '2px solid #d32f2f', borderRadius: 12, cursor: 'pointer', fontWeight: 'bold' }}
                >
                  ✕ DECLINE
                </button>
              </div>
            </div>
            
            <div style={{ height: 380, borderRadius: 16, overflow: 'hidden', border: '1px solid #e0e0e0', boxShadow: '0 4px 16px rgba(0,0,0,0.06)', position: 'relative' }}>
              <MapContainer center={activeOrigin ? [activeOrigin.lat, activeOrigin.lng] : [assignment.patient_location.lat, assignment.patient_location.lng]} zoom={13} style={{ height: '100%', width: '100%' }}>
                <TileLayer url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png" />
                <RouteBoundsFitter start={activeOrigin} end={assignment.patient_location} routePoints={roadRoute} fitTrigger={fitTrigger} />
                {activeOrigin && (
                  <Marker position={[activeOrigin.lat, activeOrigin.lng]} icon={createDriverAmbulanceIcon(telemetry.heading)}>
                    <Popup>Your Ambulance ({activeOrigin.lat.toFixed(5)}, {activeOrigin.lng.toFixed(5)})</Popup>
                  </Marker>
                )}
                <Marker position={[assignment.patient_location.lat, assignment.patient_location.lng]} icon={driverPatientIcon}>
                  <Popup>Patient Location</Popup>
                </Marker>
                {roadRoute.length >= 2 && (
                  <>
                    <Polyline positions={roadRoute} pathOptions={{ color: '#1a73e8', weight: 8, opacity: 0.35, lineCap: 'round', lineJoin: 'round' }} />
                    <Polyline positions={roadRoute} pathOptions={{ color: '#2563eb', weight: 5, opacity: 0.95, lineCap: 'round', lineJoin: 'round' }} />
                  </>
                )}
              </MapContainer>
              {isLoadingRoute && roadRoute.length === 0 && (
                <div style={{ position: 'absolute', top: 12, left: 12, zIndex: 900, background: 'rgba(15,23,42,0.88)', color: 'white', padding: '6px 12px', borderRadius: '16px', fontSize: '0.82rem', fontWeight: 'bold' }}>
                  🔄 Calculating driving route...
                </div>
              )}
            </div>
          </div>
        )}

        {(status === 'en_route_to_patient' || status === 'en_route_to_hospital') && assignment && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '20px' }}>
            {/* Mission status & action card */}
            <div style={{ padding: '22px 28px', background: 'white', borderRadius: '16px', border: '1px solid #eee', boxShadow: '0 4px 16px rgba(0,0,0,0.05)', display: 'flex', flexWrap: 'wrap', justifyContent: 'space-between', alignItems: 'center', gap: '16px' }}>
              <div>
                <div style={{ fontSize: '0.85rem', color: '#888', textTransform: 'uppercase', fontWeight: 'bold' }}>Current Mission Objective • {unitDisplayName}</div>
                <div style={{ fontSize: '1.4rem', fontWeight: 'bold', color: status === 'en_route_to_patient' ? '#1565c0' : '#2e7d32', marginTop: '2px' }}>
                  {status === 'en_route_to_patient' ? '📍 Driving to Pick Up Patient' : `🏥 Transporting Patient to ${assignment.hospital.name}`}
                </div>
                <div style={{ fontSize: '0.9rem', color: '#666', marginTop: '4px' }}>
                  Patient Condition: <strong>{assignment.emergency_type} ({assignment.severity})</strong>
                </div>
              </div>

              <div style={{ display: 'flex', gap: '12px', alignItems: 'center', flexWrap: 'wrap' }}>
                {status === 'en_route_to_patient' ? (
                  <button 
                    onClick={() => updateStatus('en_route_to_hospital')}
                    style={{ padding: '16px 28px', fontSize: 17, background: '#1565c0', color: 'white', border: 'none', borderRadius: 12, cursor: 'pointer', fontWeight: 'bold', boxShadow: '0 4px 14px rgba(21, 101, 192, 0.3)' }}
                  >
                    ✓ Confirm Patient Picked Up
                  </button>
                ) : (
                  <button 
                    onClick={() => updateStatus('arrived_at_hospital')}
                    style={{ padding: '16px 28px', fontSize: 17, background: '#2e7d32', color: 'white', border: 'none', borderRadius: 12, cursor: 'pointer', fontWeight: 'bold', boxShadow: '0 4px 14px rgba(46, 125, 50, 0.3)' }}
                  >
                    ✓ Confirm Arrived at Hospital
                  </button>
                )}
              </div>
            </div>

            {/* Live GPS Tracking Control & Hardware Telemetry Banner */}
            <div style={{ background: 'white', padding: '16px 22px', borderRadius: '16px', border: '1px solid #e2e8f0', boxShadow: '0 4px 14px rgba(0,0,0,0.04)', display: 'flex', flexWrap: 'wrap', justifyContent: 'space-between', alignItems: 'center', gap: '16px' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: '14px', flexWrap: 'wrap' }}>
                <span style={{ 
                  display: 'inline-flex', 
                  alignItems: 'center', 
                  gap: '8px', 
                  padding: '6px 14px', 
                  borderRadius: '20px', 
                  fontWeight: 'bold', 
                  fontSize: '0.85rem',
                  background: trackingStatus === 'live' ? '#dcfce7' : (trackingStatus === 'permission_denied' ? '#fee2e2' : '#fef9c3'),
                  color: trackingStatus === 'live' ? '#166534' : (trackingStatus === 'permission_denied' ? '#991b1b' : '#854d0e')
                }}>
                  <span style={{ width: 8, height: 8, borderRadius: '50%', background: trackingStatus === 'live' ? '#22c55e' : (trackingStatus === 'permission_denied' ? '#ef4444' : '#eab308') }}></span>
                  {trackingStatus === 'live' && 'LIVE GPS STREAMING'}
                  {trackingStatus === 'starting' && 'STARTING GPS...'}
                  {trackingStatus === 'stale' && 'GPS SIGNAL STALE'}
                  {trackingStatus === 'permission_denied' && 'GPS PERMISSION DENIED'}
                  {trackingStatus === 'unavailable' && 'GPS UNAVAILABLE'}
                  {trackingStatus === 'stopped' && 'GPS SHARING PAUSED'}
                  {trackingStatus === 'idle' && 'GPS IDLE'}
                </span>

                <div style={{ fontSize: '0.88rem', color: '#475569', display: 'flex', gap: '16px', flexWrap: 'wrap' }}>
                  {telemetry.accuracy !== null && (
                    <span>🎯 Accuracy: <strong>±{telemetry.accuracy}m</strong></span>
                  )}
                  {telemetry.speed !== null && (
                    <span>⚡ Speed: <strong>{telemetry.speed} km/h</strong></span>
                  )}
                  {telemetry.heading !== null && (
                    <span>🧭 Heading: <strong>{telemetry.heading}°</strong></span>
                  )}
                  {lastGpsTime && (
                    <span>🕒 Updated: <strong>{new Date(lastGpsTime).toLocaleTimeString()}</strong></span>
                  )}
                </div>

                {errorMessage && (
                  <div style={{ color: '#dc2626', fontSize: '0.82rem', fontWeight: 600 }}>
                    ⚠️ {errorMessage}
                  </div>
                )}
              </div>

              <div style={{ display: 'flex', gap: '10px' }}>
                {isTracking ? (
                  <button 
                    onClick={() => stopTracking('manual_pause')}
                    style={{ padding: '8px 16px', background: '#fee2e2', color: '#991b1b', border: '1px solid #fecaca', borderRadius: '8px', cursor: 'pointer', fontWeight: 'bold', fontSize: '0.85rem' }}
                  >
                    ⏹ Pause GPS
                  </button>
                ) : (
                  <button 
                    onClick={() => startTracking()}
                    style={{ padding: '8px 16px', background: '#dcfce7', color: '#166534', border: '1px solid #bbf7d0', borderRadius: '8px', cursor: 'pointer', fontWeight: 'bold', fontSize: '0.85rem' }}
                  >
                    📡 Resume GPS
                  </button>
                )}
              </div>
            </div>

            {/* Live Navigation Metrics Card */}
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: '14px' }}>
              <div style={{ background: 'white', padding: '16px 20px', borderRadius: '14px', border: '1px solid #e2e8f0', borderLeft: '4px solid #2563eb', boxShadow: '0 2px 6px rgba(0,0,0,0.03)' }}>
                <div style={{ fontSize: '0.78rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>Live Road ETA</div>
                <div style={{ fontSize: '1.35rem', fontWeight: 'bold', color: '#1e40af', marginTop: '4px' }}>
                  ⏱️ {formatDriverCountdown()}
                </div>
              </div>
              <div style={{ background: 'white', padding: '16px 20px', borderRadius: '14px', border: '1px solid #e2e8f0', borderLeft: '4px solid #059669', boxShadow: '0 2px 6px rgba(0,0,0,0.03)' }}>
                <div style={{ fontSize: '0.78rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>Remaining / Total</div>
                <div style={{ fontSize: '1.25rem', fontWeight: 'bold', color: '#065f46', marginTop: '4px' }}>
                  📏 {formatDistance()} <span style={{ fontSize: '0.85rem', color: '#64748b' }}>/ {formatTotalDistance()}</span>
                </div>
              </div>
              <div style={{ background: 'white', padding: '16px 20px', borderRadius: '14px', border: '1px solid #e2e8f0', borderLeft: '4px solid #0284c7', boxShadow: '0 2px 6px rgba(0,0,0,0.03)' }}>
                <div style={{ fontSize: '0.78rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>Ambulance GPS</div>
                <div style={{ fontSize: '0.95rem', fontWeight: 'bold', color: '#0f172a', marginTop: '6px', fontFamily: 'monospace' }}>
                  {activeOrigin ? `${activeOrigin.lat.toFixed(5)}, ${activeOrigin.lng.toFixed(5)}` : 'Waiting'}
                </div>
              </div>
              <div style={{ background: 'white', padding: '16px 20px', borderRadius: '14px', border: '1px solid #e2e8f0', borderLeft: '4px solid #ef4444', boxShadow: '0 2px 6px rgba(0,0,0,0.03)' }}>
                <div style={{ fontSize: '0.78rem', color: '#64748b', textTransform: 'uppercase', fontWeight: 'bold' }}>Patient Coordinates</div>
                <div style={{ fontSize: '0.95rem', fontWeight: 'bold', color: '#991b1b', marginTop: '6px', fontFamily: 'monospace' }}>
                  {assignment.patient_location ? `${assignment.patient_location.lat.toFixed(5)}, ${assignment.patient_location.lng.toFixed(5)}` : '—'}
                </div>
              </div>
            </div>

            {routeError && (
              <div style={{ background: '#fffbeb', border: '1px solid #f59e0b', color: '#92400e', padding: '10px 16px', borderRadius: '12px', display: 'flex', justifyContent: 'space-between', alignItems: 'center', fontSize: '0.88rem', fontWeight: 600 }}>
                <span>⚠️ {routeError}</span>
                <button
                  onClick={() => { lastFetchTimeRef.current = 0; setRouteRetryNonce(n => n + 1); }}
                  style={{ background: '#d97706', color: 'white', border: 'none', padding: '5px 12px', borderRadius: '6px', cursor: 'pointer', fontWeight: 'bold', fontSize: '0.8rem' }}
                >
                  Retry Route
                </button>
              </div>
            )}

            {/* Map Card */}
            <div style={{ height: '540px', borderRadius: '16px', overflow: 'hidden', border: '1px solid #e0e0e0', boxShadow: '0 4px 20px rgba(0,0,0,0.07)', position: 'relative' }}>
              <MapContainer 
                center={activeOrigin ? [activeOrigin.lat, activeOrigin.lng] : [assignment.patient_location.lat, assignment.patient_location.lng]} 
                zoom={13} 
                style={{ height: '100%', width: '100%' }}
              >
                <TileLayer url="https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png" />
                <RouteBoundsFitter start={activeOrigin} end={activeDestination} routePoints={roadRoute} fitTrigger={fitTrigger} disabled={isFollowing} />
                {activeOrigin && <MapRecenter center={[activeOrigin.lat, activeOrigin.lng]} enabled={isFollowing} onUserDrag={() => setIsFollowing(false)} />}
                {activeOrigin && (
                  <Marker position={[activeOrigin.lat, activeOrigin.lng]} icon={createDriverAmbulanceIcon(telemetry.heading)}>
                    <Popup>Ambulance ({activeOrigin.lat.toFixed(5)}, {activeOrigin.lng.toFixed(5)})</Popup>
                  </Marker>
                )}
                {assignment?.patient_location && (
                  <Marker position={[assignment.patient_location.lat, assignment.patient_location.lng]} icon={driverPatientIcon}>
                    <Popup>Patient Location</Popup>
                  </Marker>
                )}
                {assignment?.hospital?.location && (
                  <Marker position={[assignment.hospital.location.lat, assignment.hospital.location.lng]} icon={driverHospitalIcon}>
                    <Popup>{assignment.hospital.name}</Popup>
                  </Marker>
                )}
                {roadRoute.length >= 2 && (
                  <>
                    <Polyline 
                      positions={roadRoute} 
                      pathOptions={{ color: '#1a73e8', weight: 9, opacity: 0.35, lineCap: 'round', lineJoin: 'round' }} 
                    />
                    <Polyline 
                      positions={roadRoute} 
                      pathOptions={{ color: '#2563eb', weight: 5, opacity: 0.95, lineCap: 'round', lineJoin: 'round' }} 
                    />
                  </>
                )}
              </MapContainer>
              {isLoadingRoute && (
                <div style={{ position: 'absolute', top: '14px', left: '14px', zIndex: 1000, background: 'rgba(15, 23, 42, 0.88)', color: 'white', padding: '8px 14px', borderRadius: '20px', fontSize: '0.82rem', fontWeight: 'bold' }}>
                  🔄 Calculating driving road route...
                </div>
              )}
              <div style={{ position: 'absolute', bottom: '20px', right: '20px', zIndex: 1000, display: 'flex', gap: '10px' }}>
                <button
                  onClick={() => { setIsFollowing(false); setFitTrigger(n => n + 1); }}
                  style={{ background: !isFollowing ? '#0f172a' : 'white', color: !isFollowing ? 'white' : '#1e293b', border: '1px solid #cbd5e1', borderRadius: '24px', padding: '10px 16px', fontWeight: 'bold', fontSize: '0.85rem', cursor: 'pointer', boxShadow: '0 4px 12px rgba(0,0,0,0.15)' }}
                >
                  🗺️ Fit Full Route
                </button>
                <button
                  onClick={() => setIsFollowing(true)}
                  style={{ background: isFollowing ? '#2563eb' : 'white', color: isFollowing ? 'white' : '#2563eb', border: '1px solid #2563eb', borderRadius: '24px', padding: '10px 16px', fontWeight: 'bold', fontSize: '0.85rem', cursor: 'pointer', boxShadow: '0 4px 12px rgba(37,99,235,0.25)' }}
                >
                  🎯 {isFollowing ? 'Following Vehicle' : 'Follow Vehicle'}
                </button>
              </div>
            </div>
          </div>
        )}
        
        {status === 'arrived_at_hospital' && (
          <div style={{ padding: '70px 40px', flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', textAlign: 'center', background: 'white', borderRadius: '16px', border: '1px solid #eee', boxShadow: '0 4px 14px rgba(0,0,0,0.05)' }}>
            <div style={{ fontSize: '4.5rem', marginBottom: '20px', color: '#4caf50' }}>✅</div>
            <h2 style={{ margin: '0 0 10px 0', color: '#222', fontSize: '1.8rem' }}>Mission Completed!</h2>
            <p style={{ color: '#666', fontSize: '1.05rem', margin: 0 }}>Patient successfully transferred to {assignment?.hospital?.name || 'the emergency department'}. Resetting unit to available...</p>
          </div>
        )}
      </div>
    </div>
  );
}
