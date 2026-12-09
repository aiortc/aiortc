import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

from aioice import (
    Candidate,
    CandidatePairStats,
    Connection,
    ConnectionClosed,
    TransportPolicy,
)
from pyee.asyncio import AsyncIOEventEmitter

from . import clock
from .exceptions import InvalidStateError
from .rtcconfiguration import RTCIceServer, RTCIceTransportPolicy
from .stats import RTCIceCandidatePairStats, RTCIceCandidateStats, RTCStatsReport

ICE_TRANSPORT_POLICIES = {
    RTCIceTransportPolicy.ALL: TransportPolicy.ALL,
    RTCIceTransportPolicy.RELAY: TransportPolicy.RELAY,
}

# See https://datatracker.ietf.org/doc/html/rfc7064
# transport is not defined by RFC 7064 and rejected by browsers.
STUN_REGEX = re.compile(
    r"(?P<scheme>stun|stuns)\:(?P<host>[^?:]+)(\:(?P<port>[0-9]+?))?"
    r"(\?transport=(?P<transport>.*))?"
)
# See https://datatracker.ietf.org/doc/html/rfc7065
TURN_REGEX = re.compile(
    r"(?P<scheme>turn|turns)\:(?P<host>[^?:]+)(\:(?P<port>[0-9]+?))?"
    r"(\?transport=(?P<transport>.*))?"
)

logger = logging.getLogger(__name__)


@dataclass
class RTCIceCandidate:
    """
    The :class:`RTCIceCandidate` interface represents a candidate Interactive
    Connectivity Establishment (ICE) configuration which may be used to
    establish an RTCPeerConnection.
    """

    candidate: Optional[str] = None
    component: Optional[int] = None
    foundation: Optional[str] = None
    ip: Optional[str] = None
    port: Optional[int] = None
    priority: Optional[int] = None
    protocol: Optional[str] = None
    type: Optional[str] = None
    relatedAddress: Optional[str] = None
    relatedPort: Optional[int] = None
    sdpMid: Optional[str] = None
    sdpMLineIndex: Optional[int] = None
    tcpType: Optional[str] = None


@dataclass
class RTCIceParameters:
    """
    The :class:`RTCIceParameters` dictionary includes the ICE username
    fragment and password and other ICE-related parameters.
    """

    usernameFragment: Optional[str] = None
    "ICE username fragment."

    password: Optional[str] = None
    "ICE password."

    iceLite: bool = False


def candidate_from_aioice(x: Candidate) -> RTCIceCandidate:
    return RTCIceCandidate(
        component=x.component,
        foundation=x.foundation,
        ip=x.host,
        port=x.port,
        priority=x.priority,
        protocol=x.transport,
        relatedAddress=x.related_address,
        relatedPort=x.related_port,
        tcpType=x.tcptype,
        type=x.type,
    )


def candidate_pair_stats_id(pair: CandidatePairStats) -> str:
    return f"candidate-pair_{id(pair.local_candidate)}_{id(pair.remote_candidate)}"


def candidate_to_aioice(x: RTCIceCandidate) -> Candidate:
    return Candidate(
        component=x.component,
        foundation=x.foundation,
        host=x.ip,
        port=x.port,
        priority=x.priority,
        related_address=x.relatedAddress,
        related_port=x.relatedPort,
        transport=x.protocol,
        tcptype=x.tcpType,
        type=x.type,
    )


def connection_kwargs(servers: list[RTCIceServer]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}

    for server in servers:
        if isinstance(server.urls, list):
            uris = server.urls
        else:
            uris = [server.urls]

        for uri in uris:
            parsed = parse_stun_turn_uri(uri)

            if parsed["scheme"] == "stun":
                # only a single STUN server is supported
                if "stun_server" in kwargs:
                    continue

                kwargs["stun_server"] = (parsed["host"], parsed["port"])
            elif parsed["scheme"] in ["turn", "turns"]:
                # only a single TURN server is supported
                if "turn_server" in kwargs:
                    continue

                # only 'udp' and 'tcp' transports are supported
                if parsed["scheme"] == "turn" and parsed["transport"] not in [
                    "udp",
                    "tcp",
                ]:
                    continue
                elif parsed["scheme"] == "turns" and parsed["transport"] != "tcp":
                    continue

                # only 'password' credentialType is supported
                if server.credentialType != "password":
                    continue

                kwargs["turn_server"] = (parsed["host"], parsed["port"])
                kwargs["turn_ssl"] = parsed["scheme"] == "turns"
                kwargs["turn_transport"] = parsed["transport"]
                kwargs["turn_username"] = server.username
                kwargs["turn_password"] = server.credential

    return kwargs


def parse_stun_turn_uri(uri: str) -> dict[str, Any]:
    if uri.startswith("stun"):
        match = STUN_REGEX.fullmatch(uri)
    elif uri.startswith("turn"):
        match = TURN_REGEX.fullmatch(uri)
    else:
        raise ValueError("malformed uri: invalid scheme")

    if not match:
        raise ValueError("malformed uri")

    # set port
    parsed: dict[str, Any] = match.groupdict()
    if parsed["port"]:
        parsed["port"] = int(parsed["port"])
    elif parsed["scheme"] in ["stuns", "turns"]:
        parsed["port"] = 5349
    else:
        parsed["port"] = 3478

    # set transport
    if parsed["scheme"] == "turn" and not parsed["transport"]:
        parsed["transport"] = "udp"
    elif parsed["scheme"] == "turns" and not parsed["transport"]:
        parsed["transport"] = "tcp"
    elif parsed["scheme"] in ["stun", "stuns"]:
        if parsed["transport"] is not None:
            raise ValueError(
                "malformed uri: " + parsed["scheme"] + " must not contain transport"
            )
        del parsed["transport"]

    return parsed


class RTCIceGatherer(AsyncIOEventEmitter):
    """
    The :class:`RTCIceGatherer` interface gathers local host, server reflexive
    and relay candidates, as well as enabling the retrieval of local
    Interactive Connectivity Establishment (ICE) parameters which can be
    exchanged in signaling.
    """

    def __init__(
        self,
        iceServers: Optional[list[RTCIceServer]] = None,
        iceTransportPolicy: RTCIceTransportPolicy = RTCIceTransportPolicy.ALL,
        local_username: Optional[str] = None,
        local_password: Optional[str] = None,
    ) -> None:
        super().__init__()

        if iceServers is None:
            iceServers = self.getDefaultIceServers()
        ice_kwargs = connection_kwargs(iceServers)

        self._connection = Connection(
            ice_controlling=False,
            local_username=local_username,
            local_password=local_password,
            transport_policy=ICE_TRANSPORT_POLICIES[iceTransportPolicy],
            **ice_kwargs,
        )
        self._remote_candidates_end = False
        self.__state = "new"

    @property
    def state(self) -> str:
        """
        The current state of the ICE gatherer.
        """
        return self.__state

    async def gather(self) -> None:
        """
        Gather ICE candidates.
        """
        if self.__state == "new":
            self.__setState("gathering")
            await self._connection.gather_candidates()
            self.__setState("completed")

    @classmethod
    def getDefaultIceServers(cls) -> list[RTCIceServer]:
        """
        Return the list of default :class:`RTCIceServer`.
        """
        return [RTCIceServer("stun:stun.l.google.com:19302")]

    def getLocalCandidates(self) -> list[RTCIceCandidate]:
        """
        Retrieve the list of valid local candidates associated with the ICE
        gatherer.
        """
        return [candidate_from_aioice(x) for x in self._connection.local_candidates]

    def getLocalParameters(self) -> RTCIceParameters:
        """
        Retrieve the ICE parameters of the ICE gatherer.

        :rtype: RTCIceParameters
        """
        return RTCIceParameters(
            usernameFragment=self._connection.local_username,
            password=self._connection.local_password,
        )

    def __setState(self, state: str) -> None:
        self.__state = state
        self.emit("statechange")


class RTCIceTransport(AsyncIOEventEmitter):
    """
    The :class:`RTCIceTransport` interface allows an application access to
    information about the Interactive Connectivity Establishment (ICE)
    transport over which packets are sent and received.

    :param gatherer: An :class:`RTCIceGatherer`.
    """

    def __init__(self, gatherer: RTCIceGatherer) -> None:
        super().__init__()
        self.__iceGatherer = gatherer
        self.__monitor_task: Optional[asyncio.Future[None]] = None
        self.__start: Optional[asyncio.Event] = None
        self.__state = "new"
        self._connection = gatherer._connection
        self._role_set = False

        # expose recv / send methods
        self._recv = self._connection.recv
        self._send = self._connection.send

    @property
    def iceGatherer(self) -> RTCIceGatherer:
        """
        The ICE gatherer passed in the constructor.
        """
        return self.__iceGatherer

    @property
    def role(self) -> str:
        """
        The current role of the ICE transport.

        Either `'controlling'` or `'controlled'`.
        """
        if self._connection.ice_controlling:
            return "controlling"
        else:
            return "controlled"

    @property
    def state(self) -> str:
        """
        The current state of the ICE transport.
        """
        return self.__state

    async def addRemoteCandidate(self, candidate: Optional[RTCIceCandidate]) -> None:
        """
        Add a remote candidate.

        :param candidate: The new candidate or `None` to signal end of candidates.
        """
        if not self.__iceGatherer._remote_candidates_end:
            if candidate is None:
                self.__iceGatherer._remote_candidates_end = True
                await self._connection.add_remote_candidate(None)
            else:
                await self._connection.add_remote_candidate(
                    candidate_to_aioice(candidate)
                )
                self.__updateChecking()

    def getRemoteCandidates(self) -> list[RTCIceCandidate]:
        """
        Retrieve the list of candidates associated with the remote
        :class:`RTCIceTransport`.
        """
        return [candidate_from_aioice(x) for x in self._connection.remote_candidates]

    async def start(self, remoteParameters: RTCIceParameters) -> None:
        """
        Initiate connectivity checks.

        :param remoteParameters: The :class:`RTCIceParameters` associated with
                                  the remote :class:`RTCIceTransport`.
        """
        if self.state == "closed":
            raise InvalidStateError("RTCIceTransport is closed")

        # handle the case where start is already in progress
        if self.__start is not None:
            await self.__start.wait()
            return
        self.__start = asyncio.Event()
        self.__monitor_task = asyncio.ensure_future(self._monitor())

        self.__updateChecking()
        self._connection.remote_is_lite = remoteParameters.iceLite
        self._connection.remote_username = remoteParameters.usernameFragment
        self._connection.remote_password = remoteParameters.password
        try:
            await self._connection.connect()
        except ConnectionError:
            self.__setState("failed")
        else:
            self.__setState("completed")
        self.__start.set()

    async def stop(self) -> None:
        """
        Irreversibly stop the :class:`RTCIceTransport`.
        """
        if self.state != "closed":
            self.__setState("closed")
            await self._connection.close()
            if self.__monitor_task is not None:
                await self.__monitor_task
                self.__monitor_task = None

    def _get_stats(self, transportId: str) -> tuple[RTCStatsReport, Optional[str]]:
        report = RTCStatsReport()
        selectedId = None
        timestamp = clock.current_datetime()
        pairs = self._connection.get_statistics()
        for pair in pairs:
            if pair.selected:
                selectedId = candidate_pair_stats_id(pair)
            local_id = "local-candidate_" + str(id(pair.local_candidate))
            remote_id = "remote-candidate_" + str(id(pair.remote_candidate))
            report.add(
                RTCIceCandidatePairStats(
                    timestamp=timestamp,
                    type="candidate-pair",
                    id=candidate_pair_stats_id(pair),
                    transportId=transportId,
                    localCandidateId=local_id,
                    remoteCandidateId=remote_id,
                    state=pair.state,
                    nominated=pair.nominated,
                    packetsSent=pair.packets_sent,
                    packetsReceived=pair.packets_received,
                    bytesSent=pair.bytes_sent,
                    bytesReceived=pair.bytes_received,
                    totalRoundTripTime=pair.total_round_trip_time,
                    requestsReceived=pair.requests_received,
                    requestsSent=pair.requests_sent,
                    responsesReceived=pair.responses_received,
                    responsesSent=pair.responses_sent,
                    consentRequestsSent=pair.consent_requests_sent,
                    currentRoundTripTime=pair.current_round_trip_time,
                )
            )
        candidates = [
            ("local-candidate", c) for c in self._connection.local_candidates
        ] + [("remote-candidate", c) for c in self._connection.remote_candidates]
        for pair in pairs:
            candidates.append(("local-candidate", pair.local_candidate))
            candidates.append(("remote-candidate", pair.remote_candidate))
        for stats_type, candidate in candidates:
            report.add(
                RTCIceCandidateStats(
                    timestamp=timestamp,
                    type=stats_type,
                    id=f"{stats_type}_{id(candidate)}",
                    transportId=transportId,
                    address=candidate.host,
                    port=candidate.port,
                    protocol=candidate.transport,
                    candidateType=candidate.type,
                    priority=candidate.priority,
                    foundation=candidate.foundation,
                )
            )
        return report, selectedId

    async def _monitor(self) -> None:
        while True:
            event = await self._connection.get_event()
            if isinstance(event, ConnectionClosed):
                if self.state == "completed":
                    self.__setState("failed")
                return

    def __log_debug(self, msg: str, *args: object) -> None:
        logger.debug(f"RTCIceTransport(%s) {msg}", self.role, *args)

    def __setState(self, state: str) -> None:
        # The "closed" state is final, even if connectivity checks were still
        # in progress when stop() was called (W3C WebRTC section 5.6).
        if state != self.__state and self.__state != "closed":
            self.__log_debug("- %s -> %s", self.__state, state)
            self.__state = state
            self.emit("statechange")

            # no more events will be emitted, so remove all event listeners
            # to facilitate garbage collection.
            if state == "closed":
                self.iceGatherer.remove_all_listeners()
                self.remove_all_listeners()

    def __updateChecking(self) -> None:
        # Checks need a candidate pair, so remain in "new" until one can exist
        # (W3C WebRTC section 5.6.4).
        if (
            self.__start is not None
            and self.state == "new"
            and self.__iceGatherer.getLocalCandidates()
            and self.getRemoteCandidates()
        ):
            self.__setState("checking")
