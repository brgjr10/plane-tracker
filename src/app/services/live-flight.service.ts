import { Injectable, signal, inject, NgZone } from '@angular/core';
import { environment } from '../../environments/environment';
import { Aircraft } from '../models/aircraft.model';
import { AIRPORTS } from '../data/seed-data';
import { isPlausibleRoute } from '../utils/geo';
import { FlightSimulatorService } from './flight-simulator.service';

/**
 * The single source of aircraft for the UI. Production builds listen to the
 * backend WebSocket (/ws/flights); development and static-demo builds fly the
 * client-side simulator, so no backend is needed.
 */
@Injectable({ providedIn: 'root' })
export class LiveFlightService {
  private readonly zone = inject(NgZone);

  private readonly fleetSignal = signal<Aircraft[]>([]);
  readonly fleet = this.fleetSignal.asReadonly();
  readonly connected = signal(false);

  /** Feed error surfaced to the UI when reconnect retries are exhausted. */
  private readonly feedErrorSignal = signal<string | null>(null);
  readonly feedError = this.feedErrorSignal.asReadonly();

  private readonly simulator = inject(FlightSimulatorService);
  private ws?: WebSocket;

  /** Reconnect backoff: 3s, doubling, capped at 60s. Retries never stop. */
  private readonly RECONNECT_INITIAL_MS = 3000;
  private readonly RECONNECT_MAX_MS = 60000;
  /** Failed attempts before the user is told the feed is down. */
  private readonly ERROR_AFTER_ATTEMPTS = 3;
  private reconnectAttempts = 0;

  constructor() {
    if (environment.useSimulator) {
      this.startSimulator();
    } else {
      this.connect();
    }
  }

  private startSimulator(): void {
    this.connected.set(true);
    this.fleetSignal.set(this.simulator.sample(Date.now()));
    this.zone.runOutsideAngular(() =>
      setInterval(() => this.fleetSignal.set(this.simulator.sample(Date.now())), 200),
    );
  }

  private connect(): void {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const host = window.location.host;
    const url = `${protocol}//${host}/ws/flights`;
    log('connecting', url);

    this.ws = new WebSocket(url);

    this.ws.onopen = () => {
      this.zone.run(() => {
        this.connected.set(true);
        this.reconnectAttempts = 0;
        this.feedErrorSignal.set(null);
      });
      log('connected');
    };

    this.ws.onmessage = (event: MessageEvent) => {
      try {
        const payload = JSON.parse(event.data);
        if (payload.type === 'fleet' && Array.isArray(payload.aircraft)) {
          const aircraft = this.uniqueIds(
            payload.aircraft.map((a: unknown) => this.normalise(a)),
          );
          this.zone.run(() => this.fleetSignal.set(aircraft));
        }
      } catch (err) {
        log('bad message', err);
      }
    };

    this.ws.onclose = () => {
      this.zone.run(() => this.connected.set(false));
      this.ws = undefined;

      this.reconnectAttempts++;
      // Show the banner once; dismissing it keeps it closed until a reconnect.
      if (this.reconnectAttempts === this.ERROR_AFTER_ATTEMPTS) {
        this.zone.run(() =>
          this.feedErrorSignal.set('Live feed unavailable. Retrying in the background…'),
        );
      }
      const backoffMs = Math.min(
        this.RECONNECT_INITIAL_MS * 2 ** (this.reconnectAttempts - 1),
        this.RECONNECT_MAX_MS,
      );
      log(`disconnected; reconnecting in ${backoffMs}ms`);
      setTimeout(() => this.connect(), backoffMs);
    };

    this.ws.onerror = (err) => {
      log('error', err);
    };
  }

  /** Clear the feed error state (e.g. user dismissed the error banner). */
  clearFeedError(): void {
    this.feedErrorSignal.set(null);
  }

  /** Two transponders can share a callsign; the UI keys everything by flightId. */
  private uniqueIds(fleet: Aircraft[]): Aircraft[] {
    const seen = new Set<string>();
    return fleet.map((ac) => {
      const flightId = seen.has(ac.flightId) ? `${ac.flightId}-${ac.icao24}` : ac.flightId;
      seen.add(flightId);
      return flightId === ac.flightId ? ac : { ...ac, flightId };
    });
  }

  /** Map the backend's Aircraft-shaped dict onto the strict Aircraft interface. */
  private normalise(a: unknown): Aircraft {
    const src = a as Record<string, unknown>;
    const latitude = Number(src['latitude'] ?? 0);
    const longitude = Number(src['longitude'] ?? 0);
    // The backend guesses routes from the airline prefix alone. Only keep a
    // guess the aircraft's actual position is consistent with.
    let source = String(src['source'] ?? '');
    let destination = String(src['destination'] ?? '');
    const from = AIRPORTS[source];
    const to = AIRPORTS[destination];
    if (!from || !to || !isPlausibleRoute(from, { latitude, longitude }, to)) {
      source = '';
      destination = '';
    }
    return {
      icao24: String(src['icao24'] ?? ''),
      flightId: String(src['flightId'] ?? src['icao24'] ?? ''),
      airline: String(src['airline'] ?? ''),
      aircraft: String(src['aircraft'] ?? ''),
      source,
      destination,
      latitude,
      longitude,
      altitude: Number(src['altitude'] ?? 0),
      heading: Number(src['heading'] ?? 0),
      speed: Number(src['speed'] ?? 0),
      progress: Number(src['progress'] ?? 0),
      departure: String(src['departure'] ?? ''),
      eta: String(src['eta'] ?? ''),
      onGround: Boolean(src['onGround'] ?? false),
    };
  }
}

function log(...args: unknown[]): void {
  console.debug('[LiveFlightService]', ...args);
}
