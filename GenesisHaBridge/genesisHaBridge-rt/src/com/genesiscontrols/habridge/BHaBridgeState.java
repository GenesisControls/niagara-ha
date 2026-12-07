package com.genesiscontrols.habridge;

import javax.baja.nre.annotations.NiagaraType;
import javax.baja.sys.BFrozenEnum;
import javax.baja.sys.Sys;
import javax.baja.sys.Type;

/**
 * BHaBridgeState - where the link to Home Assistant stands. A machine-readable companion to the free-text
 * statusText, so a station graphic or a BQL query can test the state without parsing prose.
 *
 * Ordinals are part of the saved station: never renumber them, and only ever append.
 */
@NiagaraType
public final class BHaBridgeState extends BFrozenEnum
{
  /** Switched off deliberately, or never configured. Nothing is held. */
  public static final int DISABLED   = 0;
  /** A broker is configured and a connection is being attempted. */
  public static final int CONNECTING = 1;
  /** Connected to the broker and publishing. */
  public static final int ONLINE     = 2;
  /** Was online and is not: no broker, refused, or the keepalive lapsed. */
  public static final int DOWN       = 3;
  /**
   * Online, but refusing to write because the dead-man has expired and everything held has been released.
   * Distinct from DOWN on purpose: the link is fine, the SAFETY decided, and those want different responses.
   */
  public static final int SAFE       = 4;

  public static final BHaBridgeState disabled   = new BHaBridgeState(DISABLED);
  public static final BHaBridgeState connecting = new BHaBridgeState(CONNECTING);
  public static final BHaBridgeState online     = new BHaBridgeState(ONLINE);
  public static final BHaBridgeState down       = new BHaBridgeState(DOWN);
  public static final BHaBridgeState safe       = new BHaBridgeState(SAFE);

  public static final BHaBridgeState DEFAULT = disabled;

  public static BHaBridgeState make(int ordinal) { return (BHaBridgeState) disabled.getRange().get(ordinal, false); }
  public static BHaBridgeState make(String tag)  { return (BHaBridgeState) disabled.getRange().get(tag); }

  private BHaBridgeState(int ordinal) { super(ordinal); }

  public static final Type TYPE = Sys.loadType(BHaBridgeState.class);
  @Override public Type getType() { return TYPE; }
}
