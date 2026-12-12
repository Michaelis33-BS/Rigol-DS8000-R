"""DS8034-R initial programming example."""
# Creator: Jeff Michaelis
from rigol_ds8000r import RigolDS8000R

# Replace with your scope IP. Native raw TCP SCPI is tried first.
RESOURCE = "192.168.13.102"

with RigolDS8000R(RESOURCE, timeout=10000) as scope:
    print("Connected:", scope.idn)
    print("SCPI transport:", scope.transport_name)
    ch1 = scope.channel(1)
    # Ordinary setter/getter methods are validated at the Python layer.
    ch1.enable(True)
    ch1.coupling("DC")
    ch1.scale(0.5)
    scope.time_scale(0.001)
    scope.edge_trigger(channel=1, level=0, slope="POS")
    scope.run()
    print("Sample rate:", scope.sample_rate(), "samples/s")
    print("CH1 voltage scale:", ch1.scale(), "V/div")

    # Direct manual SCPI access covers the rest of the programming guide.
    print("Oscilloscope state:", scope.query(":TRIGger:STATus?"))
    print("Peak-to-peak:", scope.measure("VPP", 1), "V")

    # Take 1000 on-screen samples without requiring NumPy or Matplotlib.
    data = scope.waveform(channel=1, points=1000, mode="NORM")
    data.csv("channel1.csv")
    print("Saved", len(data.voltages), "samples")
