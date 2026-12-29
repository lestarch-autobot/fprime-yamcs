package org.yamcs.mdb;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import java.util.List;
import java.util.Map;

import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;
import org.yamcs.YConfiguration;
import org.yamcs.parameter.AggregateValue;
import org.yamcs.parameter.ArrayValue;
import org.yamcs.parameter.ParameterValue;

class FprimeVectorSizeDecoderTest {

    private static Mdb mdb;

    @BeforeAll
    static void loadMdb() throws Exception {
        YConfiguration.setupTest(null);
        String file = FprimeVectorSizeDecoderTest.class.getResource("/nested-vectors.xml").getPath();
        mdb = MdbFactory.createInstance(
                List.of(YConfiguration.wrap(Map.of("type", "xtce", "args", Map.of("file", file)))), false, false);
    }

    private static ContainerProcessingResult process(int... bytes) {
        byte[] packet = new byte[bytes.length];
        for (int i = 0; i < bytes.length; i++) {
            packet[i] = (byte) bytes[i];
        }
        XtceTmExtractor extractor = new XtceTmExtractor(mdb);
        extractor.provideAll();
        return extractor.processPacket(packet, 0, 0, 0, mdb.getSequenceContainer("/Test/Packet"));
    }

    private static ParameterValue value(ContainerProcessingResult result, String name) {
        return result.getParameterResult().getFirstInserted(mdb.getParameter("/Test/" + name));
    }

    @Test
    void eachVectorIsSizedByItsOwnSize() {
        ContainerProcessingResult result = process(0, 2, 10, 11, 0, 0, 0, 3, 20, 21, 22, 0, 1, 30, 99);

        int[][] expected = { { 10, 11 }, {}, { 20, 21, 22 }, { 30 } };
        ArrayValue vectors = (ArrayValue) value(result, "vectors").getEngValue();
        for (int i = 0; i < expected.length; i++) {
            AggregateValue vector = (AggregateValue) vectors.getElementValue(i);
            assertEquals(Integer.toString(expected[i].length), vector.getMemberValue("size").getStringValue());
            ArrayValue items = (ArrayValue) vector.getMemberValue("items");
            assertEquals(expected[i].length, items.flatLength());
            for (int j = 0; j < expected[i].length; j++) {
                assertEquals(expected[i][j], items.getElementValue(j).getUint32Value());
            }
        }
        // The item after the vectors is read from the right offset
        assertEquals(99, value(result, "after").getEngValue().getUint32Value());
    }

    @Test
    void sizeIsPublishedOnceHoldingTheLastSize() {
        ContainerProcessingResult result = process(0, 2, 10, 11, 0, 1, 20, 0, 3, 30, 31, 32, 0, 1, 40, 99);

        assertEquals(1, result.getParameterResult().count(mdb.getParameter("/Test/fprime_vector_size")));
        assertEquals(1, value(result, "fprime_vector_size").getEngValue().getSint64Value());
    }

    @Test
    void sizeAboveMaximumIsRejected() {
        for (int[] packet : new int[][] { { 0, 4, 1, 2, 3, 4 }, { 0xFF, 0xFF, 1, 2, 3, 4 } }) {
            ContainerProcessingResult result = process(packet);
            assertNotNull(result.exception);
            assertTrue(result.exception.getMessage().contains("exceeds the maximum size 3"),
                    result.exception.getMessage());
            assertNull(value(result, "vectors"));
        }
    }

    @Test
    void argumentsAreRequired() {
        for (Map<String, Object> args : List.<Map<String, Object>> of(
                Map.of(), Map.of("parameter", "/Test/fprime_vector_size"), Map.of("max", 3),
                Map.of("parameter", "/Test/fprime_vector_size", "max", "3"))) {
            assertThrows(IllegalArgumentException.class, () -> new FprimeVectorSizeDecoder(null, null, args));
        }
    }
}
